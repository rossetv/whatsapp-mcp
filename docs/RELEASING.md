# Releasing

For maintainers. [Release Please](https://github.com/googleapis/release-please) does the work.

1. Merge changes to `main` with [conventional commits](../CONTRIBUTING.md#commits). Release Please keeps a release pull request up to date.
2. Merge that pull request. It updates `CHANGELOG.md` and the versions, tags the release, and publishes the Linux bridge, the Python packages and `SHA256SUMS.txt`.

**If publishing fails,** run the *Release (Manual Fallback)* workflow with the tag.

**To choose the version yourself,** end a commit message with:

```text
Release-As: 1.2.0
```
