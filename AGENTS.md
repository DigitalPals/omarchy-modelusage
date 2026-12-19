# Working on Model Usage

## How to answer

- Always answer concisely and in plain English: short sentences, everyday words, the answer first. Leave out filler,
  jargon and long lists unless someone asks for more detail.

## Where to verify a change

Run `fast-test` in your development worktree. The Dragon has no installed Omarchy desktop.
The Beast runs the QML checks on a private headless Wayland display. For a change to the
desktop checks themselves, run `fast-test run -- tests/ci-qml /opt/omarchy` to exercise
that environment. Report these as headless checks. Leave the desktop alone for code-only
work or when asked to avoid a restart.

## Verify the installed Omarchy widget

For a live change, use the actual desktop user's Wayland session. If it is unavailable,
report which checks passed and that live verification is outstanding. Do not start a
second shell or change the installed plugin link to make a development worktree live.

1. From the installed plugin checkout, confirm it contains the intended change. Compare
   `git rev-parse HEAD` with the intended revision and inspect `git status --short` for
   local edits. Stop if the installed files differ from the ones you tested.
2. Run `previous=$(scripts/check-desktop.sh)` and check that it succeeded. It checks the
   session, tools and installed plugin path, then prints the running shell PID. If any
   check fails, resolve the mismatch before restarting.
3. After the final QML or JavaScript edit, run `omarchy restart shell` once. The command
   handles session setup, shutdown and readiness. Avoid `pkill`, a second shell and
   manual cache clearing.
4. In the same terminal run `scripts/check-desktop.sh "$previous"`. It requires a new
   PID, a successful shell ping and the widget's IPC target. This checks readiness.
   Confirm the actual result in the next step.

5. Reopen the affected view and verify the requested behavior in the actual
   desktop widget. For Costs:

   ```bash
   omarchy-shell digitalpals.model-usage costs
   ```

   Allow the panel to render and any scan to settle. For collector/pricing
   changes, refresh while Costs is selected:

   ```bash
   omarchy-shell digitalpals.model-usage refresh
   ```

   Visually inspect the panel or take and inspect a screenshot. Keep temporary
   screenshots out of the repository; crop away unrelated desktop content.
   For a removed UI element, verify its absence, rather than just checking
   that the plugin's IPC target exists.

6. Check the new instance's log for relevant load/runtime errors:

   ```bash
   quickshell log -p /usr/share/omarchy/shell --no-color -t 80
   ```

   Report only the application and verification that actually completed. If
   verification fails, investigate instead of claiming that a successful IPC
   call applied the change. Further QML/JS edits require another restart and
   verification after the final edit.

### Why restart the shell?

The Omarchy file watcher can miss changes behind a plugin symlink. Rescanning plugins
can find the plugin while the running shell still displays stale QML. Restart as the
desktop user. The collectors and shell restart require no root access.

## Testing (fast testing)
- After a change, run `fast-test` in the repository folder. It tests only what changed since `main` (commits,
  staged and unstaged edits, new files): quick tests here on The Dragon, heavy ones (VMs, Nix, databases, wide
  changes) on The Beast by itself. `fast-test --dry-run` shows what it would run and why.
- Exit 0 passed, 1 failed, 2 couldn't run (say so; don't run the full suite here instead). When it fails, its output
  ends with the failing step's last lines; the whole log is in `.git/fast-test/`.
- Don't run the full test suite and don't wait for GitHub CI. `fast-test --full` runs everything on The Beast, only
  when someone asks for it.
- A failing test runs once more before it counts as failing (fast-test does this itself). Never skip or weaken a test
  to make it pass.
- Every night The Beast runs the full suite of `main`; failures are reported in the morning.
