# Everyday tasks

**Bring host changes into a VM.** The VM's working copy is a git checkout,
so `git pull` works as usual. Your Mac's repository is also mounted
read-only at its host path, so commits you haven't pushed can be fetched
directly. Run this inside the VM:

```bash
git fetch /Users/<you>/Developer/preludian/myapp main
```

To copy files that are not in git, such as an edited `.env`, run
`lima-ai sync preludian/myapp feat-login`. It never deletes anything in the
VM, but it overwrites files that exist on both sides with the host's copy.
It asks first if the VM has uncommitted changes, or if the VM's repository
is on a different branch or commit than the host's.

**Refresh Claude, git or AWS config** after changing `~/.claude`,
`~/.gitconfig` or `~/.aws` on the Mac, after a new `aws sso login`, or after
running `lima-ai auth` again: `lima-ai sync-claude preludian/myapp feat-login`.

**Pause a VM** to free memory: `lima-ai stop …` and later `lima-ai start …`.

**Open a VM's app on `localhost`.** Each VM has its own address, and that is
the one to use day to day. Some apps only work when they are opened as
`localhost`: an OAuth provider, for example, often accepts redirect URIs on
`localhost` only. For those, run this on your Mac, in a terminal of its own:

```bash
lima-ai port-forward
```

Pick the VM from the menu, then answer the port question; Enter takes 3000.
`http://localhost:3000` on the Mac now reaches port 3000 in that VM until
you press Ctrl-C. To skip the questions, name the VM and the ports:
`lima-ai port-forward preludian/myapp feat-login 3000`. Name every port the
browser needs, such as a frontend and its API (`3000 8000`), and write
`8080:3000` when the Mac port should differ from the VM's. You can start it
before the dev server. A Mac port can go to one VM at a time.

**Save and move Docker data.** Every VM has docker-backup and a folder
shared with your Mac, `/backups` in the VM and `~/Developer/backups/docker`
on the Mac. From a shell in the VM:

```bash
lima-ai shell preludian/myapp feat-login
docker compose stop
docker-backup backup --from-docker-compose compose.yaml /backups/myapp-feat-login-$(date -u +%Y%m%dT%H%M%SZ)
docker compose start
```

[Docker backups](docker-backups.md) has the restore side, the whole-daemon
variant, and how to move data to and from the Mac's Docker.

## What is copied into a VM

- **Claude config**, from `~/.claude`: `CLAUDE.md`, `RTK.md`,
  `settings.json`, `statusline-command.sh`, `skills/`, `plugins/`,
  `commands/` and `agents/`. Hooks that run files the VM won't have are
  removed, unless you choose to keep them (see **Host hooks** below). Paths under your home folder are rewritten to the VM's home;
  paths under `~/Developer` are left as they are, since the VM mounts them
  at the same place. History, sessions, caches, credentials and
  `~/.claude.json` stay on your Mac. Sessions created in the VM survive a
  `sync-claude`.
  After the copy, `lima-ai-claude-setup` runs in the VM: it marks Claude's
  onboarding as done in the VM's own `~/.claude.json`, so the token logs
  you in without the first-run wizard, and runs `rtk init -g --auto-patch`,
  which adds the rtk hook to `settings.json`, writes `RTK.md` and
  references it from `CLAUDE.md`.
  It also writes `LIMA_AI.md` into the VM's `~/.claude` and references it
  from `CLAUDE.md` the same way. That note tells Claude it is running in a
  VM while your browser is on the Mac: bind anything that listens on a port
  to `0.0.0.0`, and give you URLs with the VM's name (from
  `lima-ai-info --fqdn`) instead of `localhost` or an IP address. When a dev
  server refuses the VM's name (Vite, Django and Rails check it), Claude
  tells you and suggests the change; it does not edit the project's
  configuration unless you ask. When an app has to be opened as `localhost`,
  Claude tells you to run `lima-ai port-forward` on your Mac; it cannot run
  it from the VM. The note exists only in the VM: it is never
  written to your Mac's `~/.claude` or into the project.
- **Host hooks**, the ones you tick. A hook in `settings.json` is removed
  when its command runs a file under your home folder that the VM does not
  receive, such as a script in `~/.claude/hooks/`. The first time `new` or
  `sync-claude` finds such hooks, it shows them in a checklist, one row per
  command with the events it runs on; a hook is listed only when what it
  runs is a file on your Mac. A path with a space counts when the command
  quotes or escapes it, as the shell needs; a path with a `..` step is
  never listed. Ticked hooks stay in the VM's
  `settings.json`, and their script files are copied to the same place
  under the VM's home; the folders on the way to a script take your Mac's
  permissions and times, also when they already exist in the VM. The answer is saved as `hooks` (ticked) and
  `hooks_skipped` (declined) under `[sync]` in `config.toml` and reused for
  every VM; you are asked again only when a hook appears that is in neither
  list. `--hooks` shows the checklist again (or says there is nothing to choose
  from), `--no-hooks` copies none for
  that run and saves nothing, and outside a terminal nothing is asked and
  the saved list applies. Only the script file itself is copied: a script
  that needs files next to it, other programs, or something running on
  your Mac will fail in the VM, so leave it unticked. Unticking a hook
  later takes it out of the VM's `settings.json` on the next `sync-claude`;
  the script file stays in the VM, unused.
- **Git config**: `~/.gitconfig` without the Mac-only parts: difftool and
  mergetool entries, the `osxkeychain` credential helper, and signing
  programs installed only on the Mac. When a signing program is removed,
  commit signing is turned off in the VM. Your global ignore file and
  `~/.ssh/known_hosts` are copied too.
- **SSH private keys**, only if you say so. The first time `new` or
  `sync-claude` finds private keys in `~/.ssh`, it lists them and asks
  whether to copy them into the VM (default: no). The answer is saved as
  `ssh_keys` under `[sync]` in `config.toml`, so you are asked once; edit
  the file to change it. Keys are recognised by their content, not their
  name, and land in the VM's `~/.ssh` with mode 600 together with their
  `.pub` files. `~/.ssh/config` is never copied, so a key with a
  non-standard name is only used when the forwarded agent holds it or you
  add a `config` entry in the VM yourself. The VM disk under `~/.lima` is
  not encrypted; `lima-ai destroy` deletes it along with the keys.
- **AWS config**, if you say yes. When `~/.aws` on the Mac has a `config`,
  a `credentials` file or SSO tokens under `sso/cache`, `new` and
  `sync-claude` ask "Copy your AWS config and SSO session (~/.aws) into the
  VM?" (default: yes); `--aws` and `--no-aws` answer without asking, and
  outside a terminal the answer is yes. Those files land in the VM's
  `~/.aws` with the folder at mode 700 and the files at 600; nothing
  already in the VM's `~/.aws` is deleted. `credentials` is copied as it
  is, so any long-lived access key in it ends up on the VM's unencrypted
  disk, where the agent has root; say no, or `--no-aws`, for a workspace
  that should not have it. A profile that uses SSO works
  until the copied token expires. Then either log in again on the Mac and
  run `sync-claude`, or log in inside the VM with
  `aws sso login --use-device-code`. `cli/cache` is not copied; the VM
  derives role credentials again from the token. The file is copied as is,
  so a profile whose `credential_process` runs a Mac-only program
  (aws-vault, 1Password's `op`) does not work in the VM.
- **The project**, including `.git/` and `.env*` files. Left out:
  `node_modules/`, `target/`, `.venv/`, `venv/`, `__pycache__/`, `dist/`,
  `build/`, `.next/`, `.nuxt/`, `.turbo/`, `.cache/` and `.DS_Store`.
- **Anything else you need**, with your own commands. List them as
  `post_create` under `[new]` in `config.toml` and `lima-ai new` runs them
  on your Mac once the VM is ready, for example to copy a settings file one
  of your hook scripts reads. See [Configuration](configuration.md).

!!! warning "Upgrading from 0.12"

    VMs cloned from a `dev-base` built by lima-ai 0.12 or earlier have no
    `aws` or `session-manager-plugin`. Run `lima-ai base --rebuild`; VMs
    created after that have both.
