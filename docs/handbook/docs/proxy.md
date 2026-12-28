---
title: Behind a proxy
description: What Kwik has to know about nginx, Caddy and Traefik, and a complete configuration for each
---

# Behind a proxy

A proxy in front of the application takes the connections of the clients, speaks TLS with them, and opens connections of its own to Kwik. So to Kwik every request comes from the proxy, over plain HTTP. The proxy says in two headers how it was before: `X-Forwarded-For` has the address of the client, and `X-Forwarded-Proto` is `https`.

It matters who the client is. The [login limit](authentication.md#login-limit) goes by the address, and so does the limit on [links for a new password](authentication.md#reset-limits). When Kwik does not know its proxy, all clients have the address of the proxy, and five wrong passwords of anybody make everybody wait who uses that account.

Any client can send these headers too. So Kwik believes them only from a proxy that you have told it about, and the proxy has to write them itself.

## Which setting {#setting}

| The proxy | Set |
|---|---|
| Runs on the same machine and connects to `127.0.0.1` | Nothing. |
| Is in another container, or on another machine of a private network | `KWIK_PROXY_COUNT=1` |
| Stands behind another proxy, as the load balancer of a cloud or a CDN | `KWIK_PROXY_COUNT=2` |
| Has a fixed address, and others in its network can reach Kwik too | `KWIK_FORWARDED_ALLOW_IPS` with the address, with the count or without |

`KWIK_PROXY_COUNT` counts from the right of `X-Forwarded-For`, where each proxy adds the address of whoever has connected to it. What a client has invented is further left, and is not used. Kwik believes the headers from private addresses only (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `::1`, `fc00::/7` and `fe80::/10`) and from a unix socket. Whoever reaches Kwik past the proxy from the internet is not believed; whoever does so from a private network is, unless you set `KWIK_FORWARDED_ALLOW_IPS` too.

Do not set a number that is too high: the client could choose its address then. Do not publish the port of the application either. In Docker Compose, leave `ports` to the proxy.

The server that `kwik` starts follows these settings. If you start uvicorn yourself, give it `--no-proxy-headers` with a count: otherwise it reads the headers first, and Kwik cannot see any more whether they come from a proxy.

## nginx {#nginx}

nginx hands on whatever `X-Forwarded-For` the client has sent, until you tell it to add the address itself. A `proxy_pass` alone lets every client choose its address.

```nginx title="nginx.conf"
events {}

http {
    # For WebSockets: "upgrade" when the client asks for one, and nothing for every other request.
    map $http_upgrade $connection_upgrade {
        default upgrade;
        ''      '';
    }

    # Whoever asks for another name gets no answer. Without this block nginx would hand such requests on too.
    server {
        listen 80 default_server;
        listen 443 ssl default_server;
        ssl_reject_handshake on;
        return 444;
    }

    server {
        listen 80;
        server_name api.example.com;
        return 301 https://$host$request_uri;
    }

    server {
        listen 443 ssl;
        server_name api.example.com;
        ssl_certificate /etc/nginx/certs/fullchain.pem;
        ssl_certificate_key /etc/nginx/certs/privkey.pem;

        # nginx refuses more than 1 MB otherwise. A little above KWIK_UPLOADS_MAX_BYTES, so that Kwik gives the answer.
        client_max_body_size 110m;

        gzip on;
        gzip_vary on;
        gzip_types application/json application/jsonl application/x-ndjson text/csv text/plain;

        location / {
            proxy_pass http://app:8080;
            # The default since nginx 1.29.7. WebSockets need it.
            proxy_http_version 1.1;
            # The name that nginx has checked, with the port, which Kwik compares with the Origin of a page.
            # nginx before 1.29.3 does not start with the last two: write $host alone there.
            proxy_set_header Host $host$is_request_port$request_port;
            # The address of the client, and whether it came over https.
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            # WebSockets.
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            # How long a stream or a WebSocket may be silent. The default is 60 seconds.
            proxy_read_timeout 1h;
        }
    }
}
```

```dotenv title="Kwik behind nginx"
KWIK_PROXY_COUNT=1
KWIK_RESPONSE_COMPRESSION=false
```

nginx collects what it compresses. For event streams and JSON lines Kwik sends `X-Accel-Buffering: no`, and nginx then passes each line on at once.

## Caddy {#caddy}

Caddy gets the certificate by itself, writes both headers, and takes the place of whatever the client has sent in them. WebSockets work without a word.

```caddy title="Caddyfile"
api.example.com {
	encode zstd gzip
	reverse_proxy app:8080
}
```

```dotenv title="Kwik behind Caddy"
KWIK_PROXY_COUNT=1
KWIK_RESPONSE_COMPRESSION=false
```

Caddy has no limit for the size of an upload, and none for how long a stream may be silent.

## Traefik {#traefik}

Traefik has two files: one for what it reads at the start, and one with the routes. It writes both headers too, and takes the place of what the client has sent.

```yaml title="traefik.yml"
entryPoints:
  web:
    address: ":80"
    http:
      redirections:
        entryPoint:
          to: websecure
  websecure:
    address: ":443"
    transport:
      respondingTimeouts:
        # How long an upload may take as a whole. The default is 60 seconds.
        readTimeout: 30m

providers:
  file:
    filename: /etc/traefik/dynamic.yml
```

```yaml title="dynamic.yml"
http:
  routers:
    app:
      entryPoints: [websecure]
      rule: Host(`api.example.com`)
      middlewares: [compress]
      service: app
      tls: {}

  middlewares:
    compress:
      compress: {}

  services:
    app:
      loadBalancer:
        servers:
          - url: http://app:8080

tls:
  certificates:
    - certFile: /etc/traefik/certs/fullchain.pem
      keyFile: /etc/traefik/certs/privkey.pem
```

```dotenv title="Kwik behind Traefik"
KWIK_PROXY_COUNT=1
KWIK_RESPONSE_COMPRESSION=false
```

Traefik can also get the certificate itself, with a `certificatesResolver` in place of the files. If you write the routes as labels of a container, the names are the same: `traefik.http.routers.app.rule`, and so on.

## Two proxies in a row {#two-proxies}

Here Traefik takes the connections of the clients, and hands them to an nginx that belongs to the application. In `dynamic.yml` the `url` is that of nginx. The inner proxy differs from the one above in one line: it hands on the scheme that the outer one has written. With `$scheme` it would say `http`, since that is how the outer one has reached it.

```nginx title="nginx.conf behind another proxy"
events {}

http {
    map $http_upgrade $connection_upgrade {
        default upgrade;
        ''      '';
    }

    server {
        listen 80;
        client_max_body_size 110m;

        location / {
            proxy_pass http://app:8080;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            # As the outer proxy has written it.
            proxy_set_header X-Forwarded-Proto $http_x_forwarded_proto;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_read_timeout 1h;
        }
    }
}
```

```dotenv title="Kwik behind two proxies"
KWIK_PROXY_COUNT=2
KWIK_RESPONSE_COMPRESSION=false
```

Only the outer proxy may reach such an nginx: whoever else does can choose the scheme. Caddy as the inner proxy replaces the headers of the outer one, until its `trusted_proxies` names it.

## Streams that are silent {#silent-streams}

A proxy cannot tell a stream that has nothing to say from an application that hangs. nginx ends a connection on which nothing has come for `proxy_read_timeout`, and a load balancer of a cloud often does so after a minute. Send something now and then, as a comment in an event stream (a line that begins with a colon), and the length of the silence does not matter. FastAPI does this for its own event streams every 15 seconds.

## The compression {#compression}

Kwik compresses its responses itself, in Python and on the processor of the worker. Where a proxy does it, turn Kwik's off with `KWIK_RESPONSE_COMPRESSION=false`, as above. Both at once do no harm: a proxy leaves what is compressed already as it is.

## What the log says {#warnings}

Kwik writes each of these lines once for each worker:

- **"Requests come from 172.18.0.5 with X-Forwarded-For, which kwik does not believe"**: all of the first 20 requests from that private address had the header. If it is your proxy, make the setting. If it is the gateway of Docker, such as `172.17.0.1`, do not: a client that uses a published port of the container can seem to come from there, and it has written the header itself.
- **"Requests come from 172.18.0.5 with and without X-Forwarded-For"**: either the proxy writes the header for every client, and the requests without it are its own, as when it asks whether the application is well. Then make the setting. Or it does not write the header, and hands on what some client has sent. Then set up the proxy first; for nginx see [above](#nginx).
- **"X-Forwarded-For has fewer entries than KWIK_PROXY_COUNT"**: one of the proxies does not add its entry, or the number is too high.
- **"The server reads X-Forwarded-For before kwik counts the proxies"**: you have started the server yourself, and it follows a list of its own, which may believe everybody. Start it with `--no-proxy-headers`.
- **"With KWIK_FORWARDED_ALLOW_IPS=\* every client can choose its address"**: `*` believes whoever connects, and takes the entry that is furthest left, which is the one that the client has written.
