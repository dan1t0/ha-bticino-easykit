# Release checklist

Everything here needs the GitHub account `dan1t0` and can be done from the
repository folder. The first experimental release, `v0.1.0`, has already been
published and the integration is on `main`. For subsequent releases, choose a
new version and follow this checklist after reviewing changes and test results.

## 0. What is where now

- The code: branch `feature/native-ha-integration`, pushed to GitHub.
- `main` on GitHub contains the native integration; the old add-on is preserved
  under `addon-reference/`.
- Tests, hassfest, HACS validation and MIT detection passed for `v0.1.0`.
  New changes need new validation; see [TEST_REPORT.md](TEST_REPORT.md).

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

The tag must match the integration version in `manifest.json`. `hacs.json`
declares the minimum Home Assistant version, not the integration version.
The following is the historical first-release example; never move or reuse it:

```sh
git tag v0.1.0
git push origin v0.1.0
```

Then on GitHub: *Releases > Draft a new release > choose the tag > **mark it as
a pre-release*** while hardware coverage is limited
([TEST_REPORT.md](TEST_REPORT.md)).

The release notes should say, in short:

- what it is: the add-on as a native integration, for every installation type;
- which checks are simulated and which have been reported on real hardware;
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
  manifest and use a matching new tag. Update the HA minimum in `hacs.json`
  only if compatibility requires it. Dependabot proposes the bumps;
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
