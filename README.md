# misc-packages

Various packages I make for my own usage. Each one lives in its own folder under `packages/`
and is published as a container image to GitHub Container Registry:

    ghcr.io/jeppevinkel/<package-name>

## Layout

    packages/<package-name>/
      Dockerfile          required, built with the package folder as the build context
      README.md           what it is and how to run it
      ...                 source, tests, compose example

The image name is the folder name.

## Releasing

Push a tag named `<package-name>/v<version>`, for example `sendspin-lights/v0.1.0`. CI builds
`linux/amd64` and `linux/arm64` and publishes `0.1.0`, `0.1` and `latest`. Pull requests and
pushes to `main` only build (and run the tests inside the Dockerfile), they never publish.

## Adding a package

Create `packages/<name>/` with a `Dockerfile`. No workflow changes are needed.
