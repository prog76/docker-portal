# Docker Portal

A browser interface for Docker container status, logs, terminal access, web ports, and Prometheus metrics.

## Run with Docker Compose

1. Copy `.env.example` to `.env` and set the Docker daemon endpoints and ingress hostnames for your environment.
2. Start the portal:

   ```sh
   docker compose up -d
   ```

Compose pulls `ghcr.io/prog76/docker-portal:latest`. To use a pinned release, change the tag in `docker-compose.yml` to a version such as `:v1.0.0`.

Open `http://<docker-host>:9099` from a trusted network.

## Security

This portal has no built-in authentication. It can control containers, read logs, and open terminal sessions through the Docker API. Access to Docker is effectively privileged host access; mounting the Docker socket read-only does not limit the API operations available through it. Restrict network access to trusted users and do not expose the portal directly to the public internet.

Keep `.env` private. It can contain remote daemon endpoints and hostnames. Metrics history is currently in memory only and is lost when the portal restarts.

## Build locally

```sh
docker build -t docker-portal:local .
```

To run a local image, set `image: docker-portal:local` in Compose.

## Publish image

The GitHub Actions workflow builds and publishes `ghcr.io/prog76/docker-portal` to GitHub Container Registry when commits are pushed to `main` and when a `v*` version tag is pushed. The `latest` tag tracks `main`; version tags are also published as immutable release references.
