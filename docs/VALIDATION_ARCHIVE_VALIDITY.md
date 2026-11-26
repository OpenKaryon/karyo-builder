# Archive validity acceptance

Both production repository/signing paths passed fresh ordinary native Debian 13
container acceptance. The rolling policy emitted a signed Valid-Until field;
the explicitly selected installation-media policy omitted that optional field.
Each case installed version one, retained a changed conffile through a signed
version-two upgrade, read the source index and purged the package while keeping
unrelated user data. APT used Signed-By without signature or expiry overrides.

Both consumers ran with networking disabled and were retired with their
temporary signing contexts afterwards. Eight repository input/capture cases
also passed. This is archive metadata and APT lifecycle evidence; it does not
establish image boot, installed upgrade or long-term signing-key maintenance.
See [captured case/log identities](VALIDATION_ARCHIVE_VALIDITY.json).
