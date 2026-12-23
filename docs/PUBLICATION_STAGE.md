# Static APT publication preparation

`repository-publication` prepares a GitHub Pages-compatible static site from an
exact signed Builder repository. It does not upload, generate a key, change a
consumer machine, or turn an installation-media archive into an online channel.
Run with native Python 3.12+, GnuPG `gpgv` and an explicitly selected HTTPS base.

```sh
karyo-builder repository-publication "$SIGNED_SNAPSHOT" \
  --manifest-sha256 "$SIGNED_MANIFEST_SHA256" \
  --key "$TRUSTED_PUBLISHER_FINGERPRINT" \
  --base-url "$APT_BASE_URL" --output out/publication
```

The base URL identifies the deployed `site/apt/` directory and ends in `/apt/`.
No deployment URL or permanent key is inferred from a preview. The complete
manifest hash and publisher fingerprint are reviewed operator inputs. Both
Release signatures and the exact clear-signed content are verified against that
fingerprint. The original signed snapshot is left unchanged.

Online inputs require the rolling validity policy and at least 24 hours of
remaining validity. Seven days is Builder's default; a deliberately selected
longer validity still needs refresh before expiry. An installation-media archive
without Valid-Until is not accepted for this operation. Consumer APT freshness
and signature checking remain enabled.

The result contains:

- `site/apt/`: verified packages, source indexes, Release signatures and public key.
- `site/.nojekyll`: ordinary static-file handling on Pages.
- `consumer/`: a dedicated public keyring and deb822 `karyo.sources` with Signed-By.
- `manifest.json`, the original signed manifest and SHA256SUMS: exact publication inputs and bytes.

The site budget defaults to 950,000,000 bytes, leaving room below the documented
1 GB Pages site limit. Exceeding it fails preparation; no package is silently
removed. Large applications belong in a separate release-backed source. This
stage does not build an IDE or implement a postinst downloader.

## Promotion and old clients

For subsequent preparations select the previous prepared publication and its
exact manifest:

```sh
karyo-builder repository-publication "$SIGNED_SNAPSHOT" \
  --manifest-sha256 "$SIGNED_MANIFEST_SHA256" \
  --key "$TRUSTED_PUBLISHER_FINGERPRINT" --base-url "$APT_BASE_URL" \
  --previous "$PREVIOUS_PUBLICATION" \
  --previous-manifest-sha256 "$PREVIOUS_MANIFEST_SHA256" \
  --output out/publication
```

The previous publication may be a completed `karyo-apt-publication-*` result
directly inside the same `--output`. Each run reads the completed result and
creates a new sibling. Partial, failed or nested directories are rejected, as is any
overlap between the previous publication and the signed snapshot.

When `--previous` is supplied, both publications must have a single dated
Release with a time zone. Preparation rejects an earlier Date before copying
retained packages. An equal Date permits a retry. To return to earlier package
contents, generate and sign a freshly dated Release.

Old pool payloads and hash-addressed indexes remain available for clients that
already cached an earlier signed Release. Conflicting bytes at an existing
package path fail rather than replacing that version. Retention accumulates
until an operator reviews expiry and pruning; the byte budget makes growth
visible before deployment. Do not simply replace the site with a fresh snapshot
that removes every previous package.

The stage adds index copies named by their signed SHA256 and supplies
`By-Hash: force` in the consumer source. This uses native APT's documented
by-hash transport without rewriting signed Release metadata. Native reprepro
may export only Sources.gz while advertising the uncompressed Sources digest;
the new site materializes that exact digest-checked content. No input snapshot
is changed and no signature is bypassed.

Upload only the prepared `site/` through the chosen Pages deployment. The
operator still must review source/license availability, intended package set,
publisher identity, repository settings and actual online APT consumption.
Preparation explicitly records `upload` and `remote_apt` as `not-run`.

## Native functional evidence

The production unsigned repository, signing and publication stages were exercised
with genuine temporary binary and source fixtures. Native Debian 13 APT 3.0.4
and Ubuntu 26.04.1 APT 3.2.1 both requested SHA256-addressed indexes over a
loopback HTTP server. After a client cached the version1 index, the site switched
to version2; the version1 install still succeeded from retained pool files.
Ordinary update, upgrade and purge passed, preserving a modified conffile,
unrelated installed packages and user data. No authentication bypass was used.

The first Debian consumer lacked gpgv and stopped before installation. The next
run exposed the compressed-only Sources representation; both logs are retained.
The completed run used the declared verifier and exact digest reconstruction.
These are local native package/HTTP results, not GitHub serving, TLS deployment,
production-key trust, real large-IDE installation or installed desktop acceptance.

Native interfaces: [APT source options](https://manpages.debian.org/trixie/apt/sources.list.5.en.html),
[GitHub Pages limits](https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits),
[GitHub Releases limits](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases).


The repeatable driver uses an ordinary native consumer image with Python, APT,
dpkg, gpg and gpgv. Its private test key is generated only in the disposable
container's tmpfs, never baked into an image or exported with results:

```sh
PYTHONPATH=src python tests/acceptance/check_repository_publication.py \
  --image karyo-builder-repository:trixie \
  --consumer-image "$NATIVE_APT_TEST_IMAGE" --output out/publication-acceptance
```
