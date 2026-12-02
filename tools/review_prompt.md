You are reviewing a pull request in the repository in the current directory.

Title: {title}

Description:
{body}

The change is the difference between commits {base} and {head}; `git diff {base} {head}` shows it. The working tree is checked out at {head}.

Review it the way a careful senior engineer would before approving a merge. Read the diff, then read as much of the surrounding code as you need to judge whether the change is correct: the callers of anything whose behaviour changes, and the inputs that can reach the changed lines.

Report only problems that this change introduces and that you would block or seriously question the merge over: wrong behaviour, crashes, regressions for existing callers, data loss, security problems. Do not report style, naming, missing tests or documentation, or concerns you could not substantiate from the code. If you find nothing of that kind, report nothing. An empty review is the right review of a correct change.

Finish with a single JSON object and nothing after it:

{{"findings": [{{"path": "<file path relative to the repository root>", "line": <line number in the new version of the file>, "body": "<the comment you would post: what is wrong, when it happens, and why>"}}]}}
