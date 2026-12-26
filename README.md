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
  - every value typed or chosen from a menu (search words aside) must come from the task, from something it noted, or (for typed text
    only) from an earlier screen of the same task, such as a code read off an inbox. Never from the current screen or
    an open menu's own options. A made-up value is refused before anything is pressed, unless the task asks it to write
    its own text. A noted value that never got typed anywhere cannot end in "fail"
  - new passwords use the browser's own strong-password suggestion (Safari / Apple Passwords), picked by name from
    the field's key button. A list of saved logins is never picked from. The lane never sees, types or logs a
    password, and the planner sees only whether a password field is filled. "Filled" is proven by the field's
    character count changing (macOS accessibility count; the text is never read)
  - password fields are recognised by their label too, because Safari reports web password inputs as plain text
    fields. A placeholder Safari reports as a value counts as empty
  - PINs and one-time codes (English and Arabic labels, one-box-per-digit fields) show only as filled in the view, the
    log and the result. A code that the task says where to find is noted and entered, not asked for
  - "stop at the password field" in the task is enforced: the lane does not press the button that sends the form there,
    does not fill the password, and sends a "done" back once if a value of the task was never entered
  - a multi-step goal keeps an earlier step's values (a birthday the site had not asked for yet) and passes them on
    until they are entered
- **Independent done-check.** When the planner says "done" after acting, a small decision model reads the screen text
  and can veto it. If that model has no key or gives no answer, the planner's provider is asked instead; only if both
  fail does "done" pass unchecked. One other use: when the task says to stop at the password and the planner asks for
  it there, the run ends as done if code finds every value entered and the check agrees. Otherwise the question
  reaches you. With the check on, a flaky shop test went from 7/11 to 17/17. A delete is
  judged by its own rules, but only when the task is a single delete with the name in quotes (`Delete the card "Old notes" from
  the board.`), the code saw the click take that item off the page, and at "done" the page is still the same with nothing new
  on it, such as an error (a "Deleted" message or a lower counter is fine). Anything else gets the usual rules, which can call a delete failed although it worked.
- **Safety.** Delete / remove / pay / buy / send / post / sign-out / password steps are held. One approval covers one press
  and the question that press opens; a second item with the same name needs a new approval. Not held: a delete picked from a
  pop-up menu, and Return while a delete question is open. The tool itself raises
  Hermes's human approval prompt with the exact action. The calling model has no parameter to approve anything.
  No answer, a "no", or nobody present (cron, `-q`) means `declined`. A "yes" covers that one press and its question (see RESULTS.md for the limits).
- **Take Over.** If you press Take Over on Bot Screen, the lane pauses without touching anything. After Hand Back it
  re-reads the screen and continues from there.

## Requirements

- macOS with Hermes Agent installed from source, `computer_use` working (cua-driver) and Bot Screen.
- Planner: `gpt-6-luna` through Hermes's `openai-codex` provider (ChatGPT subscription, no API key).
- Done-check: uses an OpenCode Go key in `OPENCODE_GO_API_KEY` (or `~/.hermes/.env`) if there is one, else
  `gpt-6-luna` through the same provider as the planner. The checking service gets the screen text and the log, with
  passwords, PINs and codes hidden where the lane recognises them. Set `FASTLANE_VERIFY=0` to switch it off.

## Install

```sh
hermes plugins install dr3007/hermes-fast-screen --ref <40-character commit SHA> --enable
hermes tools enable fast_screen          # per platform, e.g. --platform telegram
```

Tell the agent to try `screen_task` first for one-window screen work (for example in your `AGENTS.md`), and to use
`computer_use` if it returns an error.

## Tests

`./hrun` runs a script with the same Python the installed `hermes` command uses (source install or the macOS app).

| What | Command | Needs the screen |
| --- | --- | --- |
| Offline cases (fake driver, fake planner) | `./hrun tests/test_lane_offline.py` | no |
| Hiding of PINs and codes, offline | `./hrun tests/test_hidden_codes.py` | no |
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
