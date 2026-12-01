# mem20-ce Perl SDK

Apache-2.0. Real client surface over the `mem20-ce` CLI
(`pip install mem20-ce` — the CLI must be on PATH).

```perl
use Mem20CE;
my $c = Mem20CE->new;
my $id = $c->remember("the deploy key rotates Monday", tags => ["ops"]);
my $res = $c->recall("deploy key");
my $rep = $c->contamination;

# Promote a simulated record (requires recognised evidence):
# my $new = $c->promote($sim_id, confirmation => "ops-bot verified the rotation");
```

`remember` accepts a `status` option — one of the core epistemic
vocabulary (`observed`, `inferred`, `imagined`, `user_stated`,
`hypothesis`, `agent_generated`); default `observed`.
