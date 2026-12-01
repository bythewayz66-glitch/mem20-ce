# mem20-ce TypeScript SDK

Apache-2.0. Real client surface over the `mem20-ce` CLI
(`pip install mem20-ce` — the CLI must be on PATH).

```ts
import { Mem20CEClient } from "@mem20/ce";
const client = new Mem20CEClient();
const id = await client.remember("the deploy key rotates Monday");
await client.recall("deploy key");
await client.contamination();

// Promote a simulated record (requires recognised evidence):
// await client.promote(simId, { confirmation: "ops-bot verified the rotation" });
```

`remember` accepts a `status` argument — one of the core epistemic
vocabulary (`observed`, `inferred`, `imagined`, `user_stated`,
`hypothesis`, `agent_generated`); default `"observed"`.
