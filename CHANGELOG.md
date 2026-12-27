# Changelog

## 0.0.30

- `hermes forgebruecke doctor` no longer stops with an error when your personal write token is set. It says that
  the token is set and that Forgebrücke checks it in Hermes Desktop.
- The README said that only the settings page checks your write token. Hermes Desktop also checks what the token may do
  when it reads your desk in the background, without a click. It still merges and comments only on your click.

## 0.0.29

- **Your parking note stays with you.** The Park dialog says "Note (only you see it)", but in 0.0.21 to 0.0.28 Hermes
  got the note too when it read your desk, and so did its model provider. Now no Forgebrücke tool, command or prompt
  gives Hermes the note. Hermes still sees that a pull request is parked, and why it came back. The note stays on the
  Forgebrücke page and in `parked.json` in the plugin's data folder, a file Hermes' file
  tools and shell can still read. Chats in which Hermes already read a note keep it.
- `hermes forgebruecke desk`, also with `--json`, no longer prints the note, because Hermes can run that command.
- New pictures in the README.

## 0.0.28

- **Security: a mention could read your files.** In 0.0.27 and earlier, someone with write access to a repo could write
  `@file:notes.md` or `@folder:.` in a mention. Hermes then put that text file or folder list from its working folder,
  your home folder by default, into the prompt, and the answer could show it to everyone in the repo. That includes
  `MEMORY.md`. Now such a reference in a mention, or in a pull request a flow reviews, stays plain text.
- **Mentions may pause until you choose.** Hermes puts a profile's memory (`MEMORY.md`, `USER.md` or a memory service)
  into every turn, also one that answers a mention for everyone to read. Mentions now pause while the profile has
  memory. Flows, reviews and review requests go on. Answer mentions from another profile without memory, switch the
  memory off, or switch on "Let mention answers use my memory" on the Forgebrücke page. It counts from the next poll,
  without another restart. Mentions written during the pause are answered then, at most three per thread.
- After the update, and whenever memory was removed, each Forgejo thread starts a new Hermes session. The old one kept
  the memory in its stored prompt.
- A Forgejo mention can run only the tools `platform_toolsets.forgebruecke` names. Before, Hermes also gave it every
  enabled MCP server and the tools of your other plugins, although the README said otherwise. To keep an MCP server
  for mentions, add its own name to the list. A list with `all`, `*`, `hermes` or a browser toolset now pauses
  mentions; flows go on.
- The mention channel keeps answering after Hermes loads its plugins again while the gateway runs, for example when
  you enable another plugin. Before, every poll could fail until a gateway restart, when Hermes' account is not an
  admin of the repo.
- After an update, switch the plugin off and on: the desk and settings pages then run the new version's server code.
  Before, they kept the old code until Hermes was restarted. If the page still behaves as before, restart Hermes once.
- Cancel cancels from the keyboard too. In the dialogs for merging, the reviewer profile, "Let Hermes write" and
  Park, Enter or Space on Cancel used to confirm. The first three now open on Cancel.
- When Hermes makes the reviewer profile but cannot finish cleaning it, the settings page now says so and cleans it
  on one click. Before, the next click answered that all was fine while the copy still held your write token. The
  warning stays until no entry of your own memory is left in the copy. A memory file in which the reviewer has learned
  something is never erased: the page names it, and you delete your entries there. If an
  earlier version left you cleaning commands you never ran, run them now: `hermes -p forgebruecke-reviewer memory reset
  --yes --target all`, then `hermes -p forgebruecke-reviewer config unset` for `FORGEBRUECKE_BOT_ACCOUNT_TOKEN` and
  `FORGEBRUECKE_PERSONAL_WRITE_TOKEN`.
- The flow template `solo-with-agents` works on any repo. It waited for two checks only the author's server posts,
  so every flow failed after two hours. Name your own with `checks`; without them it waits for no CI. A flow file you
  made from it earlier still waits for `devops/tests` and `devops/review`: replace those names or remove the gate.
- A check name may hold spaces and brackets, as Forgejo Actions writes them: `build.yml / test (pull_request)`.
  When a name is refused, the message shows the character that is not allowed.
- A flow that fails after it merged into a branch such as `staging` says so, and says when Forgejo's answer to the
  merge was lost. Before, its comment said "Nothing was merged".
- The security audit names a webhook by its host and id. It no longer shows the full address, which for Discord,
  Slack and others is the password.
- A protection preset keeps the required checks a branch already has, unless the call names new ones, and keeps
  its list of who may push or merge (people, teams, deploy keys) where the preset has none, and a rule that binds
  admins. The audit's own advice used to switch them off.
- A comment, merge or mirror that Forgejo took is no longer reported as failed when only reading it back failed.
  Repeating it used to post the comment twice. The merge now also shows in the action log.
- `creators` on a flow's check gate now decides who can turn it green: only the named accounts' checks count.
  Before, anyone's check opened the gate and the status comment only mentioned it. With a pattern such as `ci/*`, a
  matching check from someone else keeps the gate waiting. A gate that such a check opened earlier is judged again.
- A review no longer starts when the pull request changed while its diff was read, so a verdict always belongs to
  the commit the reviewer saw.
- The settings prompt now says what happens to which guarded file, for example "This call runs sed on
  /home/you/.hermes/config.yaml. It also runs rm on /home/you/.hermes/.env." Up to five are named, the rest are counted.
  For `hermes config set` it names the setting ("on the setting approvals.mode (new value: off)"). It no longer quotes
  the command, so nothing secret in a command can show up in it.
- Writing a long table or list, or a page with a picture in it, no longer hangs the settings guard. Before, about 200
  rows could block every tool of the profile for a minute.
- An edit that `patch` receives as a patch text now asks before it changes the plugin's code, its data or the
  profile's settings, and is refused in unattended runs. Before, only edits with a `path` asked. A patch text with a
  file line that Forgebrücke cannot read asks too.
- A `hermes` command is now read much as the shell reads it, and the question names every one it finds. Before, a line break after a backslash, quotes inside a word or a
  variable could take `hermes plugins disable forgebruecke` past the settings guard, in unattended runs too. A `hermes`
  command whose verb cannot be read, such as `hermes $X`, now asks, and is refused in unattended runs. So does such a command as a
  list of words in Python code.
- The approval card says in its first sentence how many characters of a long text it leaves out, and shows the
  start and the end of the text. The card of a commit status shows the link it posts.
- Hermes' install scan rates the plugin "safe" again.
- The approval card of a flow names every gate in its first sentence, so a long file cannot hide one.
  Those that promote or merge come first.

## 0.0.27

- The settings guard now includes a truncated, secret-scrubbed excerpt of the intercepted command (with `workdir` when set), target path, or code in the approval prompt so you can verify what you are approving.
- Reduced settings guard false positives: additional read-only commands (including read-only `git branch`/`remote`/`tag`, `[[`, `<` stdin redirects, `&>/dev/null`, shell comments, read-only `xargs`, and read-only `hermes` inspection verbs) pass without prompting; mentioning `~` or `$HOME` in unrelated project commands no longer triggers a folder-holder prompt (destructive operations on ancestor folders still ask); leading compound/multiline `cd` inside a known project and subshell `(cd ...)` are handled cleanly.
- Tightened comment handling so trailing `# --help` on mutating `hermes` commands can no longer bypass the guard.
- The excerpt ends before the first secret: a secret-named word (`api_token`, `password`, `oauth`, `SSHPASS`, `Authorization`, `cred`/`creds`/`jwt`/`pat`/`psk`/`passcode`, `_KEY`/`_PASS`/`_PW`/`_AUTH` and leading-suffixed forms, lowercase compounds such as `storepass`/`dbpass`/`sshkey`/`pgpw`/`gpgkey`/`smbpass`/`smbpw`/`enckey`, subscript/tuple/`.get() or`/`] or`/positional `set` forms, also inside Python `f`/`b`/`r`/`t`-prefixed or adjacent strings, split by quotes, across POSIX `\<LF>` continuations, or obfuscated with ANSI/8-bit CSI/OSC escapes or Unicode whitespace), URL or `user:pass` credentials, tool password flags/subcommands (including quoted flags, single-/multiline/tight `subprocess` list forms, `curl -u`/`-U`/`-E`/`-K`/`-b`, `sudo -S*`, `sshpass -p`/`-d`/`-f`/stdin, `smbclient`, `lftp`, `http`/`xh`, `redis-cli`/`valkey-cli AUTH`/`-x`/`--askpass`, `ssh-keygen -N`/`-P`, `vault login`, `rclone obscure`, `ansible-vault encrypt_string`/`--vault-id`/`@prompt`, piped/heredoc/procsub/Python-stdin `kinit`, `snmp*`, …), a PEM block, a known token prefix (`sk_live_`, `hf_`, `gsk_`, `xai-`, `whsec_`, `pplx-`, `do[opr]_v1_`, `shp*_`, `sbp_`, `pypi-`, `glrt-`, `glsa_`, `glc_`, `r8_`, `re_`, `sntryu_`, `ntn_`, `lin_api_`, `tvly-`, `pcsk_`, `figd_`, `hv[sbr].`, `SG.`, `pscale_tkn_`, `dapi`, `csk-`, `tgp_v1_`, `fw_`, `fc-`, `NRAK-`, `dt0c01.`, `sq0csp-`, `sq0atp-`, `vcp_`, `rnd_`, `ops_`, `cfat_`, FAL `<uuid>:<hex>`, …) or a long mixed-case token. Nothing at or after it is shown, so no syntax that puts a value after its name (YAML on the next line, `|=`, `set KEY VALUE`, heredocs, tuples) can leak it. When a secret name, tool password flag, or credential-file flag (`sshpass -f`, `curl -K`/`--config`/`-b`/`--cookie`/`--netrc-file`, `ansible-vault --vault-id`, `ipmitool -f`, `ldap* -y`, `smbclient -A`/`--authentication-file`, `ncftp* -f`, `cryptsetup -d`/`--key-file`, `age`/`rage` `-i`/`--identity`, plus `openssl -passin`/`-passout`, `glab`/`tea`/`cargo`/`poetry`/`uv`/`npm`) comes after a pipe, redirection, temp-file stdin (`>` + `<`), heredoc, process substitution, or Python stdin/FD/file feed (`input=`, `stdin=`, `.communicate(`, `os.popen(…, 'w')`, `os.write(`, `.write(`, `.writelines(`, `.write_text(`, `.write_bytes(`, `file=…`, `open`/`.open`/`fdopen(…, 'w'/'a'/'+'/'x')`, `NamedTemporaryFile`/`TemporaryFile`/`mkstemp`), nothing before it is shown (`echo <value> | docker login --password-stdin`, `echo <value> | sudo -S …`). The excerpt reads at most the first 2,048 characters of a call, so a huge command costs what a small one does.
- The settings guard follows a session's `cd` into at most 16 possible folders; a `cd` into a folder that does not exist leaves the session where it was. Past 16 the start counts as unknown and relative settings names count as the profile's, as before 0.0.27. (Each `cd <sub>; ls` used to double the folders, so a dozen of them made every later call take seconds.)

## 0.0.26

- The mention channel stays off when its tool list contains `mcp` or any `mcp-*` toolset. The
  manifest declares `kind: platform`.
- Settings saves use stable refusal messages and prove the requested value with `hermes config get
  --json`; startup or dependency output is never presented as the refusal reason.
- A remote plain-HTTP Forgejo address warns that tokens travel without encryption. Local development
  addresses keep working without that warning.

## 0.0.25

A review round on security and correctness before the catalog's next review. Update both halves: the plugin where Hermes runs and the one Hermes Desktop loads.

- The mention channel stays off until the profile turns it on (`platforms.forgebruecke` and
  `platform_toolsets.forgebruecke`). Hermes' token alone used to make the gateway start it, the channel refused, and
  Desktop showed "Backend forgebruecke down" and Forgebruecke "Disconnected" while everything else worked.
- The mention channel posts only the answer to a mention, in that mention's thread; cron delivery and
  send_message to it are refused.
- The mention channel stays off while its tool list holds the shell, file writes, code, another agent, Hermes'
  memory or the search of past sessions, and Hermes' command-approval prompt is never posted into a public thread.
- The settings guard reads `~` and `$HOME` the way the agent's shell does, asks for commands that replace the
  profile folder by its path (`tar -x -C`, `cp -r`, `rsync`, `rm`, `mv`, `find -delete`) without the word
  "hermes", and knows `python -m hermes_cli.main` and `hermes import`.
- The settings guard reads relative paths in the session's folder, following each `cd` it can read, so a
  project's own `config.yaml` and `.env` no longer ask there; after a change of folder it cannot read they ask
  as before. Read-only `yq` and copies out of the profile pass.
- In the profile folder, the folder that holds it and the plugin's own folder, commands that unpack an archive
  there, remove with a glob (`rm -rf *`), copy into `.` or run a writing command through `xargs` now ask
  first (and are refused in cron). Reading through `xargs` (`| xargs grep`, `| xargs wc -l`) passes.
- "Always" on a flow or a protection preset now covers that one plan only.
- The agent's doctor and `hermes forgebruecke doctor` never send your personal write token; the settings
  page checks it.
- Under `plugins.isolation: host` the plugin loads without its mention channel, and a command-line turn
  there does not write.
- When this Hermes cannot say whether a person is present, the write refusal says so.
- The git credential setup no longer adds git's credential cache.
- A write answered with a web page says it may have landed; an error page that echoes the token no longer
  passes it on.
- The settings page saves its switches with `hermes config set`.
- Review workers get no built-in tools, memory or SOUL.md, Forgebrücke refuses every tool call they make, and they answer their verdict instead of writing a file; a review in the plugin's own profile no longer ends in error.
- A review gate whose profile does not enable Forgebrücke starts no worker; it ends in an error that names the command to enable it, and the flow warns when it loads.
- A review worker's summary and findings reach the pull request as plain text: mentions do not ping, links, images and HTML do not render, and issue and commit references do not link.
- A review answer nested too deeply ends the gate in an error instead of keeping it running.
- A tick that dies right after starting a review takes that review's answer instead of starting a second one.
- A comment Forgejo stored but answered with an error is no longer posted again on every tick.
- A gate that runs again on the same commit (a new flow version or an edited gate) and fails again notifies again.
- When the gateway loop cannot load its token, the settings page still says the background stopped, and why.
- The sidebar count reads nothing while Desktop is hidden and no faster than your poll interval.
- "Load it now" reads Forgebrücke's tokens again without ending the plugin host other plugins share.
- "Create a reviewer profile" asks first, says what the copy takes, and erases the copy's memories.
- The desk's Refresh no longer reruns the doctor's write-scope probes.
- The page opens only http(s) links.
- The README's disclosures name the review worker's limits, the background ticks and the cron command, the Desktop polling and the reviewer copy.

## 0.0.24

- Merge shows on every row under Waiting for me that Forgejo lets your account merge into its target branch (your
  repo permission and the branch's protection rule), also when nobody asked you to review it. It is the row's main
  button then. A draft, a pull request Forgejo cannot merge yet, and a flow row whose merge waits for someone else
  still have none. The desk asks Forgejo once per repo and branch every 5 minutes, with your write token.
- On a row that asks for your review, "Review in Forgejo" stays the main button, with the green Merge right above it.
  On every other row you may merge, Merge is the main button.
- A flow row asks for the merge right on the target branch Forgejo names now, so a pull request retargeted since the
  last flows check shows the right Merge button, and the merge dialog names the new branch.
- A merged pull request leaves Waiting for me on the click, and the sidebar number follows. A pull request with a
  flow also leaves at once when it was merged in Forgejo, without waiting for the next flows check.
- The desk read after a merge no longer checks your write token's scopes again, so it answers faster.
- Every Merge button is green: on the row and "Merge as me" in the dialog. It takes the theme's green, darkened so its
  white text stays readable in light and dark.
- Ask Hermes has one more item at the end, "Ask something else…". It drafts only the pull request's reference, so you
  type your own question. Nothing is sent.
- A row's actions stack in one narrow column at its right (Merge first), so the title and the checks get the width.
- Waiting for me has a row of repository buttons at the top once more than one repository waits: All, then one per
  repository with its count. A click shows only that repository's pull requests. The buttons keep their places, and
  the choice holds through a refresh and a tab switch. When a repository's last pull request leaves, its button goes
  and the list shows All again.
- The Repos tab shows the repos as a list or as a grid of cards (3 per row in a 1280 px window, 4 from 1600 px). The
  switch sits above the repos, and Desktop keeps your choice per profile.
- Each repo shows its open pull request count. A click on it expands the repo: its default branch's latest commit
  with its checks, then each open pull request with title, author, age, checks, Merge (the same rule and green as
  Waiting for me), Open in Forgejo and Ask Hermes. The pull requests are read when you expand, not with the page.
  A merge there updates the count, the list and Waiting for me on the click.
- Each repo also has "<n> waiting for you", which opens Waiting for me filtered to that repo, and "Ask Hermes about
  this repo", which drafts "What changed here this week?" with the repo's reference. Nothing is sent.
- In the grid, every card of a row has the same height, and the open pull request lines sit on one level, also when
  one card carries a badge such as "flow demo" or "read only".
- The desk loads about three times faster. It read Forgejo one answer after another; it now keeps 4 reads in flight.
  With 16 pull requests waiting on a real Forgejo, the desk took 10.4 s and now takes 3.7 s (median of 5 reads each),
  with the same 46 requests. Expanding a repo in the Repos tab reads its checks the same way. The flows tick still
  reads one at a time, so a rate limit still stops it at the first refused request. When one desk read fails (a rate
  limit, say), the desk starts no further reads; only the up to 3 already under way finish.

## 0.0.23

- "Create a reviewer profile" removes Forgebrücke's two tokens from the new profile with
  `hermes -p forgebruecke-reviewer config unset`, so Hermes edits its own `.env`; the plugin no longer reads or
  rewrites that file. When a removal fails, the settings page shows the commands still to run, one per line.

## 0.0.22

- The sidebar row says Forgebrücke, with the number of pull requests waiting for you: "Forgebrücke · 3" (was
  "Forgejo · 3"). Desktop takes the number from the desk's counts, so the row shows the new name with an older
  Hermes too.
- The chat tab that Ask Hermes opens is called Forgebrücke (was Forgejo).
- A Sidebar section at the end of the settings page: Show in the sidebar, and Position (lower numbers sit higher;
  Kanban is 50). Both are kept on this Desktop. The row now sits at 55, below Kanban with the other Studio
  Luftbrücke plugins (was 56). A hidden row's desk opens from the command palette: Open Forgebrücke.

## 0.0.21

- Forgejo is checked every 30 seconds by default (was 120).
- `/desk` and `/settings` say which version answers.
- The desk's note about late flows shows only when a row of a flow is on the desk.
- The settings page says when mentions and review requests stopped, and what to do.
- With Security audit on, the settings page lists repos whose default branch has no protection rule.
- A token saved after this profile's plugin host started is reported, with a button that reloads it
  (`/reload-tokens`).
- A parking area under Waiting for me. Park sets a pull request aside with a note only you see; parked rows
  leave the count and the sidebar number, and come back on their own when a draft is marked ready, on new
  commits (unless you untick that), or when someone else comments, with a Back badge, the reason, your note
  and a "What changed" link. Unpark and Undo bring a row back at once. Routes `/park` and `/unpark`.
- Comment as you: a comment icon on a waiting row posts your words with your write token, as you, and reads
  them back. It needs `write:issue` on your write token (now in the recommended scopes); a token without it
  keeps Merge. Route `/comment`. The settings guard asks before a shell call to `/comment`, `/park` or
  `/unpark`.
- The desk as text and `hermes forgebruecke desk` show parked rows: `6 waiting (1 parked)`.
- Tagline "A bridge to your Forgejo." No text says that every write asks: writes follow Hermes' approval
  setting (with approvals off, they go out unasked). The write token's risk is his sentence, the same on the
  settings page and in the manifest: it is also exposed to Hermes, ultimately giving Hermes full access to
  your account.
- Desk and settings use the full width of the pane.
- Rows read `#12 Title`; the line under the title no longer repeats the number.
- The page is called Forgebrücke (was Forgejo desk), the palette says "Open Forgebrücke", and the headers draw
  the decided mark with its wings, in one colour.
- The rules on the settings page show their text under each headline, in the maintainer's words: "Forgejo decides
  what Hermes may do" (with the write-token warning) and "You approve the important part".
- When the Desktop half and Hermes run different versions, the desk and the settings page say so, with the
  update command.
- A waiting row without a Merge button says why in its tooltip (a draft, or Forgejo cannot merge it yet).
- The mention channel stops with "Restart the gateway to finish the update" when an update only half
  arrived, instead of failing every poll; it also reads a ledger built by an older copy.

## 0.0.20

- Docs only: a shorter README with install, first use and uninstall, `CONTRIBUTING.md`, and
  screenshots and a banner in `docs/`. The code is the same as 0.0.19.
