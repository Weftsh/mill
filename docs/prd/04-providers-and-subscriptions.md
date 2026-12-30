---
id: PRD-04
status: active
summary: Provider choices, automatic 16-stage routing generated from the selection, and the consumer subscription boundary.
requirements: [PRD-16, PRD-17, PRD-18, PRD-27]
depends_on: [TRD-06, TRD-11]
---

# PRD: Providers, automatic routing and subscriptions

## Provider groups

During setup, users check off every provider or subscription they want the factory to use. At least one must be ready before the factory turns on.

| Group | Choices | Usage limits |
|---|---|---|
| API / Gateway keys (recommended for 24/7) | Vercel AI Gateway / Token Pass; OpenCode Go; OpenRouter; Anthropic, OpenAI or xAI direct API keys | No consumer-subscription weekly cap. Gateway subscriptions such as Token Pass and OpenCode Go may have their own allowances; provider rate limits, budgets, hard caps and usage charges still apply |
| Local CLI subscriptions on the user's server | Claude Pro/Max/Ultra through OpenCode's Claude Agent provider, running the user's unmodified local `claude` CLI | Subject to the plan's weekly and shorter limits. When exhausted, the worker fails over through that stage's fallback chain |
| Local CLI subscriptions on the user's server | OpenAI ChatGPT/Codex through the user's local `codex` CLI | Subject to the plan's weekly and shorter limits, with the same automatic failover behavior |

## Automatic routing

From the selection, Weft Factory builds the recommended routing matrix for every model-calling stage and utility, and shows it for review. The user can override any stage (model, escalation model) or reset it to automatic. Deterministic script stages are not in the matrix (`ADR-0004`).

| Stages | Vercel Token Pass + local Claude CLI | Vercel Token Pass only | Local CLI only |
|---|---|---|---|
| Ops model caller: Releaser | DeepSeek Flash or GLM on Vercel | DeepSeek Flash or GLM on Vercel | Lighter available model on the local CLI, or its default |
| Build: Builder, Fixer, Error fixer | GLM 5.4 or Kimi on Vercel; escalate to local Claude CLI after 2 failures | GLM 5.4 or Kimi on Vercel; escalate after 2 failures to the strongest suitable model on that Vercel account | Local CLI; a lighter model may take first attempts, escalating to its strongest model |
| Judgment: Reviewer, QA tester, Planner, Design explorer, Gardener | Local Claude CLI | Strongest suitable model on that Vercel account, falling back to Kimi or GLM 5.4 | Local CLI's strongest suitable model |
| Utility: Feedback classification | Cheap model on Vercel | Cheap model on Vercel | Cheapest available local model, or rules only |

Rules:

- Only ticked providers are used. If a model is missing from the provider's catalog, the next equivalent model on the selected providers is chosen automatically.
- OpenRouter and OpenCode Go follow the same mapping. With direct Anthropic, OpenAI or xAI keys only, ops and utility jobs get that provider's lower-cost model and other stages get its stronger models.
- If both local CLIs are selected, local Claude CLI is the default for judgment and escalation; the user can switch priority to Codex.
- QA tester and Design explorer require a model that can read images. If none of the selected providers has one, setup flags the stage instead of assigning a text-only model.
- Changing provider selection regenerates automatic assignments and keeps individual overrides. An override pointing to a removed provider is flagged.
- A local-only setup shows a warning that consumer weekly limits can stall the whole factory, and recommends adding an API or gateway key.
- API/gateway is the recommended default for every critical tier, including judgment. A local-CLI-only setup is best-effort because provider terms and enforcement can change.

## Consumer subscription boundary

The Weft Factory SaaS control plane never offers “Sign in with Claude” or “Sign in with ChatGPT” OAuth, and never stores or proxies consumer subscription tokens.

- The end user installs `claude` and `codex` and signs in directly on their own server. Those credentials stay with the vendor CLIs on that server.
- The control plane only dispatches jobs to local providers configured on the worker. It receives provider names, model names and readiness (`installed`, `signed_in`, `rate_limited`), never credentials.
- Weft runs the user's unmodified CLIs and does not redistribute consumer subscription access or pool accounts. It respects each subscription's limits; failover moves a job only to another provider or subscription the user configured on that server.
- Claude Pro/Max/Ultra and ChatGPT/Codex consumer plans have weekly limits and may have shorter limits. API keys have no consumer weekly cap, which is why API and gateway keys are recommended for 24/7 stages; usage charges, provider rate limits, provider hard caps and any user budget still apply.
- The user remains responsible for following the terms of their own provider and subscription. Product copy must not promise that local CLI use avoids provider limits.
- The local-CLI worker adapter runs the CLI inside the per-job sandbox. Credentials are exposed through the worker credential broker, not mounted host home directories (`ADR-0002`).
