# hermes-fast-screen

A fast lane for computer use in [Hermes Agent](https://github.com/NousResearch/hermes-agent) on macOS.

Normal computer use costs one full agent turn per click: look, think, click, look again. On simple one-window jobs
that is 1.5 to 2.5 minutes per task. This plugin adds one tool, `screen_task`. The agent hands over one goal for one
app window ("fill this form", "find the price of X", "open the most-viewed video") and a small streamed planner does
it, running each command as soon as its line is complete. On the same sandbox tasks the median is 9.6 seconds, and
it verified 20/20 where the normal loop verified 5/8.

It does not replace computer use. It runs on top of Hermes's own `computer_use` backend (cua-driver), inside the same
Bot Screen lease, and the agent falls back to normal computer use when the lane can't read an app.

## What it does

- **Reads, not screenshots.** The planner sees the window's accessibility elements with their live values (text in
  fields, selected menu items, toggle states) plus a short log of what it already did. Long pages are searched with
  `find "text"` instead of scrolling.
- **Streams.** One command per line, each run as soon as it's complete. After a click that changes the view, the rest
  of the plan is dropped and it re-plans from a fresh read.
- **Multi-step goals** are split once into screen-sized steps. Code (not the model) opens web addresses, switches
  apps, closes tabs and ranks "most viewed" results. A split that would drop a detail of the task (a number, an
  email, "the code is in the Inbox") is refused, and the task runs whole.
- **Every action is checked by code, not by the model saying so:**
  - typing is read back from the field; old text left behind or lost keystrokes are a failure, never "done"
  - menu choices are read back (typed as real key presses into the open menu, then arrows as a last resort)
  - `cmd+w` goes to the lane's own window only, after confirming it is in front with no pop-up (suggestion list,
    prompt) above it, and must visibly close a tab. A prompt window opening is not a closed tab, and a result it
    cannot read is never reported as closed. If a press closes nothing, closing stops for the rest of the task
  - web addresses go through the address bar and the page must actually move there
  - every value typed or chosen from a menu must come from the task, from something it noted, or (for typed text
    only) from an earlier screen of the same task, such as a code read off an inbox. Never from the current screen or
    an open menu's own options. A made-up value is refused before anything is pressed, unless the task asks it to write
    its own text. A noted value that never got typed anywhere cannot end in "fail"
  - new passwords use the browser's own strong-password suggestion (Safari / Apple Passwords), picked by name from
    the field's key button. A list of saved logins is never picked from. The lane never sees, types or logs a
    password, and the planner sees only whether a password field is filled. "Filled" is proven by the field's
    character count changing (macOS accessibility count; the text is never read)
  - password fields are recognised by their label too, because Safari reports web password inputs as plain text
    fields. A placeholder Safari reports as a value counts as empty
  - a multi-step goal keeps an earlier step's values (a birthday the site had not asked for yet) and passes them on
    until they are entered
- **Independent done-check (optional).** When the planner says "done" after acting, a small decision model looks at
  the screen and can veto it (never approve it). It fails open if the service is down. With it on, a flaky shop test
  went from 7/11 to 17/17.
- **Safety.** Delete / remove / pay / buy / send / post / sign-out / password steps are held. The tool itself raises
  Hermes's human approval prompt with the exact action. The calling model has no parameter to approve anything.
  No answer, a "no", or nobody present (cron, `-q`) means `declined`. A "yes" unlocks that one element once.
- **Take Over.** If you press Take Over on Bot Screen, the lane pauses without touching anything. After Hand Back it
  re-reads the screen and continues from there.

## Requirements

- macOS with Hermes Agent installed from source, `computer_use` working (cua-driver) and Bot Screen.
- Planner: `gpt-6-luna` through Hermes's `openai-codex` provider (ChatGPT subscription, no API key).
- Optional done-check: an OpenCode Go key in `OPENCODE_GO_API_KEY` (or `~/.hermes/.env`). Without it the check is
  off and everything else works. Set `FASTLANE_VERIFY=0` to switch it off explicitly.

## Install

```sh
hermes plugins install dr3007/hermes-fast-screen --ref <40-character commit SHA> --enable
hermes tools enable fast_screen          # per platform, e.g. --platform telegram
```

Tell the agent to try `screen_task` first for one-window screen work (for example in your `AGENTS.md`), and to use
`computer_use` if it returns an error.

## Tests

`./hrun` runs a script with the same Python the installed `hermes` command uses.

| What | Command | Needs the screen |
| --- | --- | --- |
| Offline cases (fake driver, fake planner) | `./hrun tests/test_lane_offline.py` | no |
| Mutation checks: each safety guard switched off must make the offline suite fail | `./hrun tests/mutate_new.py`, `tests/mutate_gate.py`, `tests/mutate_fence.py` | no |
| Plugin end to end, incl. the approval prompt (no human, "no", "yes") | `./hrun tests/plugin_e2e.py` | yes |
| Sign-up wizard and composer replacement, scored by the fixture's records | `./hrun tests/live_signup_fixes.py signup 1317` | yes |
| Safari address bar + verified tab closing | `./hrun tests/live_safari_go_close.py` | yes (opens its own window) |
| Take Over pause / resume | `./hrun tests/live_pause_resume.py` | yes |

Live tests run against `fixture/server.py`, a local site on 127.0.0.1 (shop, form, board, sign-up wizard, composer,
inbox) whose `/state` is the ground truth. Build the sandbox browser once with `browser/build.sh`; it only loads
`http://127.0.0.1` URLs and keeps no cookies.

Measured results are in [RESULTS.md](RESULTS.md).

## Credit

Design ideas from [Freefall](https://github.com/walidboulanouar/freefall) (MIT), read only; no code copied.

## License

MIT
