# Task notes and pull request updates

## One file per task

Copy [the template](../TASK_TEMPLATE.md) to
`docs/coworker-roadmap/progress/YYYY-MM-DD-<task>-<id>.md`. Use a descriptive
task slug and a unique identifier such as the PR number or a short commit ID.
Check for collisions before adding the file. Keep its name through rebases and
retries. Put the PR's final SHA and CI links in the PR description.

Use the directory listing as the index. Leave [the archive](../PROGRESS.md)
and unrelated task notes intact. For older tasks, also check the individual
`PROGRESS_PR_*.md` files one directory up.

## What happens when main advances

[Refresh next PR](../../../.github/workflows/refresh-next-pr.yml) runs on
pushes to main and requests for same-repository PR CI. It examines open PRs
targeting main in creation order. Drafts, forks, conflicting PRs and protected
head branches are skipped. The first eligible PR keeps its place even while
tests run. Mark it draft to defer it. Merge or close it to move on.

The workflow requests at most one clean update using the head SHA observed
during selection. It never merges a PR into main. Review conflicts manually,
preserve both authors' intended changes and run the affected tests. For
overlapping changes to the same behavior, coordinate one PR or explicitly
sequence the dependent work.

If the selected PR closes without a merge, gets deferred or changes during
selection, use **Actions → Refresh next PR → Run workflow** on main to rescan.
Also rescan after inspecting a timeout or rejected update. Check the PR first
because an interrupted request might already have succeeded.

GitHub can show **Approve workflows to run** after an update by the workflow
token. A maintainer should review the new head and approve its CI run in that
case. Keep the required status checks and branch protections enabled.
