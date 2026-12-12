# AGENTS.md

## Agent skills

### Issue tracker

Track implementation tickets and issues in GitHub Issues for
`flyingnobita/flyingnobita-deliver`, linked to the Kaneo `DLV` board. See
[Issue tracker](docs/agents/issue-tracker.md).

## Delivery

- **Tracker default:** GitHub Issues, linked to the Kaneo `DLV` board ([issue tracker](docs/agents/issue-tracker.md)).
- **Autonomous delivery:** When the user starts work in this repository (an issue, spec, tickets or a description), agents may push the work branch, open a pull request, and merge it into the default branch without a further request, provided all checks pass: the full test suite, linters, the review stage, and QA when it was run. Scope changes still require the user's approval.
