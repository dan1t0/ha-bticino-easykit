# First release: what to do, in order

Everything here needs the GitHub account `dan1t0` and can be done from the
repository folder. Nothing on this page has been done yet: the release is
**waiting for the author**.

## 0. What is where now

- The code: branch `feature/native-ha-integration`, pushed to GitHub.
- `main` on GitHub is still the add-on (upstream).
- The tests, hassfest and the HACS action pass on that branch (see
  [TEST_REPORT.md](docs/TEST_REPORT.md)); the only failing check is the licence,
  which GitHub reads from `main`.

## 1. Merge the branch into main

```sh
git switch main
git merge --ff-only feature/native-ha-integration
git push origin main
```

GitHub reads the licence from `main`: with the MIT text there, the last HACS
check turns green within minutes. Check it:

```sh
gh repo view dan1t0/ha-bticino-easykit --json licenseInfo
```

It must say `"key": "mit"`.

## 2. Tag the release

The tag, the manifest and `hacs.json` must all say the same version:
`0.1.0` (it already does in both files). A release, not only a tag:

```sh
git tag v0.1.0
git push origin v0.1.0
```

Then on GitHub: *Releases > Draft a new release > choose the tag > **mark it as
a pre-release*** — the integration has not run on a real door entry system yet
([TEST_REPORT.md](docs/TEST_REPORT.md)).

The release notes should say, in short:

- what it is: the add-on as a native integration, for every installation type;
- that this version is verified by simulation only, as a pre-release;
- that the lock buttons are disabled until enabled, on purpose;
- that the add-on can be uninstalled once the integration works.

## 3. Re-run the workflows on the release

On the *Actions* tab, run *Validate* on `main` (or push any small change). All
ten HACS checks must pass with the licence on `main`. *Validate with hassfest*
and *Tests* pass already.

## 4. The catalog (optional, can wait)

The catalog is what makes the integration appear in the search of the
Marketplace without a link. The wait is known to be long (months). The direct
link (the badge in the README) works without the catalog from day one.

To submit: fork [hacs/default](https://github.com/hacs/default), add
`dan1t0/ha-bticino-easykit` to the `integration` file (alphabetical order), and
open the pull request **from the personal account**, with the links the
template asks for: the release, a passing run of the HACS action, a passing run
of hassfest. The three GitHub settings the checks read are already in place
(description, topics, issues enabled).

## 5. Tell the add-on users

- The add-on stays where it was: `addon-reference/` is only a reference.
- A discussion or an issue on the upstream repository, if the author wants one.

## 6. After the release

- Watch the issues: the templates ask for the version, the HA version and the
  kit.
- When a new Home Assistant comes out: install it, bump `pytest-homeassistant`
  in `requirements_test.txt`, run the tests, fix, and bump `version` in the
  manifest, `hacs.json` and the tag together. Dependabot proposes the bumps;
  the tests say if they hold.
- The certificate of the SIP root is pinned and valid to 2036: if BTicino
  changes it, the option *Extra CA certificate* is the escape hatch for users
  until a release carries the new root.

## What NOT to do

- Do not force-push the branch or `main` (the branch is public now).
- Do not delete the old releases of the add-on: users who installed them keep
  their files, but the notes stay useful.
- Do not remove the reference folder: it is the licence-relevant record of what
  was ported from where.
