# mem20-ce Ruby SDK

Apache-2.0. Real client surface over the `mem20-ce` CLI
(`pip install mem20-ce` — the CLI must be on PATH).

```ruby
require "mem20_ce"
client = Mem20CE::Client.new
id = client.remember("the deploy key rotates Monday", tags: ["ops"])
puts client.recall("deploy key").inspect
puts client.contamination.inspect

# Promote a simulated record (requires recognised evidence):
# client.promote(sim_id, confirmation: "ops-bot verified the rotation")
```

`remember` accepts a `status:` keyword — one of the core epistemic
vocabulary (`observed`, `inferred`, `imagined`, `user_stated`,
`hypothesis`, `agent_generated`); default `"observed"`.
