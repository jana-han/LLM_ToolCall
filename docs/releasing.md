# Releasing

Releases are published by [`release.yml`](../.github/workflows/release.yml) when you run it by hand
or push a tag. It uses trusted publishing, so there is no token to store or leak.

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

This is done: the first release created the project.

## Once: npm

Version 0.1.0 was published by hand, because npm only accepts a trusted publisher for a package that
exists. To publish later versions from GitHub:

1. Create a GitHub environment called `npm`.
2. On npmjs.com, open the package's settings and add GitHub Actions as a trusted publisher with the
   owner and repository above, workflow `release.yml` and environment `npm`.

npm drops this setting if no release uses it within two days, so add it just before the next release.

Publishing by hand needs two-factor authentication on your npm account. If npm stages the version,
approve it on the package's page. It can take some minutes to become public.

## Each release

1. Change the version: `__version__` in `src/llm_toolcall/__init__.py`, or `npm version --no-git-tag-version`
   in `typescript`. The two versions are independent.
2. Update the changelog and merge to `main`.
3. On GitHub, open Actions → [Release](https://github.com/jana-han/LLM_ToolCall/actions/workflows/release.yml),
   choose **Run workflow**, keep the branch `main`, and pick the package. It tests, builds and publishes
   the version on `main`, then creates the tag and the GitHub release.

Pushing a tag to that commit does the same, except for the GitHub release. The tag must match the
version, or the release stops:

```bash
git tag python-v0.2.1
git push origin python-v0.2.1
```

For npm the tag is `typescript-v0.1.1`. A published version can never be replaced, only followed by a new
one.
