---
title: Import a castbot machine
section: building-agents
group: deployment
order: 4
description: Register a castbot-managed MicroVM in the local Cast CLI.
ref: ['cli:import', 'cli:connect', 'cli:shutdown', 'cli:upgrade']
---

# Import a castbot machine

`{% ref "cli:import" %}` reads a castbot export blob from stdin and stores a
local deployment for that machine. castbot shows the blob once on the
machine page, under Add to Cast CLI.

```bash
cast import < export.json
cast connect email-assistant
cast import --remove email-assistant
```

The blob must be JSON with an agent name, a castbot agent id, an https URL,
provider `microvm`, and a CLI token. The name has to match the CLI agent
name rules. The URL must be https on port 443, with no username or
password, and the host must be a subdomain of `microvm.ondigitalocean.com`.

The command writes one `deployments` row. The provider is `microvm`.
`managed_by` is `castbot`. The raw token is saved in the keychain, or in
the token file when the keychain is unavailable. A second import of the
same name replaces that local row. A name that already has a deployment
castbot does not own is left alone.

`{% ref "cli:connect" %}` uses the imported token as the agent token and
the owner's own cloud token from the environment as the edge token.
castbot does not hand out a cloud token.

`{% ref "cli:shutdown" %}` and `{% ref "cli:upgrade" %}` refuse a
castbot-managed row. castbot owns the machine.
`cast import --remove <name>` deletes only the local row and its token.
Removing the local entry does not delete the machine.
