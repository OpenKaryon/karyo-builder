# Distribution data package SDK

The optional Debian13 SDK renders distribution SVG artwork with the native
librsvg tool and provides the ordinary CMake/Python/dpkg build tools. It does
not contain the Qt application graph or run an image build. Use the shared
package command; data-package recipes still belong to the distribution source.

```sh
docker build -t karyo-builder-distro:trixie environments/distro-debian13
karyo-builder package /inputs/recipe.json --source /inputs/karyo-linux \
  --revision HEAD --image karyo-builder-distro:trixie --output /artifacts
```

Use the environment directory as the Docker context, so unrelated workspaces
and diagnostics are not sent to the daemon. The package manifest captures the
actual SDK image ID and installed tool versions. The image-stage command still
requires its own separately provisioned Debian VM and kernel.
