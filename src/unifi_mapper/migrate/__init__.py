"""``unifi-mapper migrate home-vlan``: move the untagged default network onto a tagged VLAN.

A site-wide, CLI-only plan -> review -> apply tool (issue 111). The modules split it the
way the port-change tools are split:

* :mod:`.spec` owns the inputs and their validation (which network, which VLAN, which subnets);
* :mod:`.snapshot` owns the read-only capture of every controller object the migration touches;
* :mod:`.inventory` owns the pure answer to "what pins the source network";
* :mod:`.plan` owns the plan and step models, :mod:`.planner` builds a plan from a snapshot;
* :mod:`.store` owns plan persistence and the apply claim;
* :mod:`.apply` owns the only writes (a fresh write client, per-step re-read, send, verify);
* :mod:`.validate` owns the read-only checks run before and after each phase;
* :mod:`.render` owns the terminal tables.

Nothing here is registered over MCP: the commands are in ``mcp.parity.CLI_ONLY``.
"""
