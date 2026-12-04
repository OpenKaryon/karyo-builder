# Additional image configuration

The optional `image --private-overlay DIRECTORY` interface accepts an explicit
local configuration tree. Standard builds use the selected committed recipe.
The extra input is independent of the edition, account names and application
selection. Builder does not discover environment files or user configuration.

The input must be a mode-0700 directory on the native build filesystem. Supported
subdirectories are `includes.chroot`, `hooks` and `archives`. Only regular files
and directories are accepted; links and special files are refused. Per-file
and total bounds are 64 MiB and 256 MiB. Base configuration cannot be overwritten.
The distribution owns target-side file ownership and runtime permissions.

Hooks are trusted executable build inputs. The operator must keep credentials
out of their output and process arguments. Local input contents, filenames and
individual payload hashes are omitted from the resulting public-format manifest;
only aggregate counts and the completed image hash are recorded.

An opted-in job uses restricted result permissions and a `PRIVATE-` artifact
prefix to prevent accidental distribution. Permissions do not encrypt an ISO:
any recipient can extract embedded files. No publication or deployment step is
performed by Builder. Account creation, application setup and login policy are
outside this interface.

Tests exercise capture boundaries, refusal of links and base-file replacement,
and success/failure output permissions. An interface test does not establish
installation or runtime acceptance for a particular edition.
