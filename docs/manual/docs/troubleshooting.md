# Troubleshooting

Start with `lima-ai doctor`. It checks the platform, Rosetta, Lima,
rsync, Claude Code, your SSH key, `config.toml`, the Claude token,
`dev-base` and docker-backup, then lists each problem with the command
that fixes it.

**`new` failed halfway.** The VM is kept, and the error names the step that
failed. Fix the cause, then run `lima-ai sync …` if the project copy failed,
or `lima-ai sync-claude …` for the token, Claude, git or AWS steps. To
start over, run `lima-ai destroy … --force`.

**`new` says "cannot switch to … in the VM".** The branch you asked for
exists, is not the one checked out on your Mac, and the listed files have
uncommitted changes that differ on it, so `git switch` would fail once the
project is copied. Nothing was created. Commit or stash those files, choose
another branch with `--branch`, or pass `--no-branch` to keep the current one.

**Claude asks you to log in inside a VM.** The token is read from
`~/.config/lima-ai/env` by every interactive shell, but Claude still shows
its first-run wizard (theme, then login) until `~/.claude.json` in the VM
says onboarding is done. `lima-ai sync-claude …` pushes the token again and
runs `lima-ai-claude-setup`, which sets that flag and wires rtk; inside the
VM, running `lima-ai-claude-setup` does the same.

**"dev-base is running".** Clones are made from a stopped base. Stop it with
`limactl stop dev-base`.

**A `.local` name does not resolve.** Check that the VM is running
(`lima-ai list`), then ask macOS directly:
`dscacheutil -q host -a name lima-dev-myapp-feat-login.local`. The IP on
the card the VM's shell prints (`lima-ai-info`) works as well.

**`port-forward` says a port is already in use.** Another program on your
Mac, or another `lima-ai port-forward`, is listening on it. Find it with
`lsof -nP -iTCP:3000 -sTCP:LISTEN`, or use another Mac port:
`lima-ai port-forward preludian/myapp feat-login 8080:3000`.

**`aws` says the SSO token is expired or missing.** The VM holds a copy of
the token your Mac had when the VM was created or last synced. Run
`aws sso login` on the Mac and then `lima-ai sync-claude …`, or log in
inside the VM with `aws sso login --use-device-code`.

**`git push` fails with "Permission denied (publickey)".** Load your key on
the Mac (`ssh-add -l` should list it), then open a new `lima-ai shell`; or
set `ssh_keys = true` under `[sync]` in `config.toml` and run `sync-claude`
so the VM gets its own copy.

**Compose warns "volume … was not created by Docker Compose" after a
restore.** This is harmless. Restored volumes don't carry compose's labels,
and compose uses the restored data anyway.

**Lima warns "provisioning scripts should not reference the LIMA_CIDATA
variables".** This is harmless; the base provisioning uses that variable to
add you to the `docker` group.

**`chronyc` in a VM does not answer.** Run it with `sudo`. Its network
command port is closed so that nothing from a VM is forwarded to your Mac.
