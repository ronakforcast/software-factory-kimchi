# Kimchi model source for SuperPlane

A standard-library-only Go module that packages Kimchi as a first-class model
source for [SuperPlane](https://superplane.dev). It exposes Kimchi's
defaults, a `/models`-driven catalog with an optional allowlist,
per-workspace API keys, and `key:value` request tags.

The package is a model source for SuperPlane and is not wired into the
pinned deployment: the pinned image `ghcr.io/superplanehq/superplane:v1.1.1`
does not include a named `kimchi` source, so `Provider.ModelSource()` emits
the generic `custom` source body that the image accepts today
(`superplane/bootstrap.py`'s `configure_kimchi()` posts the same shape to
`POST /api/v1/factories/{id}/model-source`).

## Defaults

| Constant | Value |
| --- | --- |
| `SourceName` | `kimchi` |
| `DisplayName` | `Kimchi` |
| `APIType` | `openai-compatible` |
| `DefaultBaseURL` | `https://llm.kimchi.dev/openai/v1` |
| `CustomSource` | `custom` |
| `DefaultTimeout` | `15s` |
| `MaxResponseBytes` | `1 << 20` (1 MiB) |
| `MaxTags` | `10` |

## Configuration

```go
type Config struct {
    APIKey  string   // required: the workspace Kimchi API key
    BaseURL string   // optional: empty resolves to DefaultBaseURL, trailing "/" trimmed
    Models  []string // optional allowlist of catalog ids
    Tags    []string // key:value request tags
}
```

`Config.Validate` returns a `*ValidationError` for an empty or
whitespace-only `APIKey`, a `BaseURL` that is neither `http` nor `https` nor
carries a host, an empty `Models` entry, or a tag that breaks the rules
below. `New(Config)` validates and normalizes the configuration (resolved
base URL, deduplicated allowlist and tags) and returns a `*Provider`.

## Model-source request body

`Provider.ModelSource()` returns the body the pinned SuperPlane image
accepts:

```json
{"source": "custom", "apiKey": "<key>", "baseUrl": "https://llm.kimchi.dev/openai/v1", "apiType": "openai-compatible"}
```

The `source` is deliberately `custom`, not `kimchi`: registering the named
source needs the upstream engine change below, and until then the existing
generic path keeps working. This payload is the only place the package
returns the API key.

## Catalog and allowlist

`Provider.ListModels(ctx)` issues `GET {baseURL}/models` with
`Authorization: Bearer <key>` and `Accept: application/json`, a 15-second
timeout and a 1 MiB response cap. It decodes the OpenAI-style
`{"data":[{"id":"..."}]}` shape, drops empty ids, deduplicates and sorts the
ids ascending. An empty allowlist returns every catalog id; a non-empty
allowlist filters the result in catalog order and every entry must exist in
the catalog — an unknown id is a `*ValidationError`, not a silent filter.
HTTP, transport, decode and size failures return a `*CatalogError` carrying
the operation, the HTTP status (0 when no response arrived) and the wrapped
cause, so `errors.Is(err, context.DeadlineExceeded)` holds for a deadline
context.

## Request tags

Tags follow Kimchi's published rules: a `key:value` pair where the key and
value are 1-64 characters, start and end with an alphanumeric character, and
otherwise contain only letters, digits, `.`, `_` and `-` (a value also allows
`@` inside). The keys `model`, `phase` and `kimchi-request` are reserved by
Kimchi and rejected (exact lowercase match). Duplicates collapse to their
first occurrence, and at most 10 tags survive deduplication. Delivery is
either the comma-separated `X-Tags` request header (`Provider.TagsHeader()`)
or the body `tags` list (`Provider.Tags()`).

## Secret handling

The API key never appears in an error string or in a formatted `Config` or
`*Provider` (`String` and `GoString` mask it as `***`). The
`ModelSourceRequest` payload is the deliberate exception, because it is the
body sent to SuperPlane.

## Upstream wiring

The pinned image `ghcr.io/superplanehq/superplane:v1.1.1` does not include a
named source; registering one upstream means touching:

- `pkg/grpc/actions/factories/switch_factory_model_source.go` — stores the
  provider and rewrites workspace agents to `runnerOpenRouter` with
  `llmProvider=custom`.
- `pkg/components/runner/openrouter/run.js` — writes an OpenCode config whose
  provider uses `@ai-sdk/openai-compatible`, the configured base URL/key and
  the selected model allowlist.

## Tests

The tests are offline (`net/http/httptest` servers only, no network):

```bash
go test ./...
```

`factory/checks.sh` does not run them; CI does
(`.github/workflows/kimchi-provider.yml`).
