# Releasing

Releases are published by [`release.yml`](../.github/workflows/release.yml) when you push a tag. It
uses trusted publishing, so there is no token to store or leak.

## Once: PyPI

1. On GitHub, create an environment called `pypi` under Settings → Environments. Add yourself as a
   required reviewer if you want to confirm each release.
2. On PyPI, open [Publishing](https://pypi.org/manage/account/publishing/) and add a pending
   publisher:

   | Field | Value |
   | --- | --- |
   | PyPI project name | `llm-toolcall` |
   | Owner | `jana-han` |
   | Repository name | `LLM_ToolCall` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

The first release creates the project. Until then the name is not reserved.

## Once: npm

npm can only add a trusted publisher to a package that exists, so publish the first version yourself:

```bash
cd typescript
npm ci
npm login
npm publish --access public
```

Then create a GitHub environment called `npm`. On npmjs.com, open the package's settings and add
GitHub Actions as a trusted publisher with the owner and repository above, workflow `release.yml` and
environment `npm`. npm drops this setting if no release uses it within two days, so add it just
before the next release.

## Each release

1. Change the version: `__version__` in `src/llm_toolcall/__init__.py`, or `npm version --no-git-tag-version`
   in `typescript`. The two versions are independent.
2. Update the changelog and merge to `main`.
3. Tag that commit. The tag must match the version, or the release stops.

```bash
git tag python-v0.1.0
git push origin python-v0.1.0
```

Use `typescript-v0.1.1` for npm. A published version can never be replaced, only followed by a new
one.
