// Package kimchiprovider implements a first-class Kimchi model source for
// SuperPlane: Kimchi's defaults, a /models-driven catalog with an optional
// allowlist, per-workspace API keys, and key:value request tags.
//
// The package is a model source for SuperPlane and is not wired into the
// pinned deployment: the pinned image ghcr.io/superplanehq/superplane:v1.1.1
// has no named "kimchi" source, so ModelSource returns the generic custom
// source request body that the image accepts today.
package kimchiprovider

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"
)

// The named Kimchi model source and the generic source the pinned SuperPlane
// image accepts today.
const (
	// SourceName is the name of the named Kimchi model source.
	SourceName = "kimchi"

	// DisplayName is the human-readable name of the model source.
	DisplayName = "Kimchi"

	// APIType is the wire protocol Kimchi's endpoint speaks.
	APIType = "openai-compatible"

	// DefaultBaseURL is Kimchi's OpenAI-compatible endpoint.
	DefaultBaseURL = "https://llm.kimchi.dev/openai/v1"

	// CustomSource is the generic model-source value the pinned SuperPlane
	// image accepts; ModelSource emits it until a named source lands
	// upstream.
	CustomSource = "custom"
)

// Request limits for one catalog call.
const (
	// DefaultTimeout bounds one catalog request.
	DefaultTimeout = 15 * time.Second

	// MaxResponseBytes caps the bytes read from one catalog response.
	MaxResponseBytes = 1 << 20

	// MaxTags is the maximum number of user tags per request.
	MaxTags = 10
)

// maskedAPIKey replaces the API key in formatted output.
const maskedAPIKey = "***"

// Config is the per-workspace configuration of the Kimchi model source.
type Config struct {
	// APIKey is the workspace Kimchi API key. It is required and never
	// appears in formatted output (see String and GoString).
	APIKey string

	// BaseURL is the OpenAI-compatible endpoint. It is optional: an empty
	// value resolves to DefaultBaseURL, and trailing "/" characters are
	// trimmed.
	BaseURL string

	// Models is an optional allowlist of catalog ids. An empty allowlist
	// returns every catalog id; a non-empty allowlist filters the catalog
	// and must name only ids the catalog contains.
	Models []string

	// Tags are key:value request tags attached to every request.
	Tags []string
}

// Validate reports whether the configuration is usable. It returns a
// *ValidationError naming the offending field.
func (c Config) Validate() error {
	_, err := normalizeConfig(c)
	return err
}

// String formats the configuration with the API key masked.
func (c Config) String() string {
	return fmt.Sprintf("kimchiprovider.Config{APIKey:%s BaseURL:%q Models:%q Tags:%q}",
		maskedAPIKey, c.BaseURL, c.Models, c.Tags)
}

// GoString formats the configuration with the API key masked.
func (c Config) GoString() string {
	return fmt.Sprintf("kimchiprovider.Config{APIKey:%q, BaseURL:%q, Models:%q, Tags:%q}",
		maskedAPIKey, c.BaseURL, c.Models, c.Tags)
}

// ValidationError reports an invalid configuration value. Its output never
// contains the API key.
type ValidationError struct {
	// Field names the offending configuration field.
	Field string
	// Reason describes why the field is invalid.
	Reason string
}

// Error implements the error interface.
func (e *ValidationError) Error() string {
	return fmt.Sprintf("kimchiprovider: invalid config: %s: %s", e.Field, e.Reason)
}

// CatalogError reports a failure fetching or decoding the model catalog. Its
// output never contains the API key or response body bytes.
type CatalogError struct {
	// Op names the failed step, such as "models request".
	Op string
	// StatusCode is the HTTP status of the response, or 0 when no response
	// arrived.
	StatusCode int
	// Err wraps the underlying cause.
	Err error
}

// Error implements the error interface.
func (e *CatalogError) Error() string {
	msg := "kimchiprovider: " + e.Op + " failed"
	if e.StatusCode != 0 {
		msg += fmt.Sprintf(": HTTP %d", e.StatusCode)
	}
	if e.Err != nil {
		msg += ": " + e.Err.Error()
	}
	return msg
}

// Unwrap returns the underlying cause.
func (e *CatalogError) Unwrap() error { return e.Err }

// Provider is a validated, normalized Kimchi model source. The API key
// lives only in the embedded configuration and never reaches formatted
// output (see String and GoString).
type Provider struct {
	cfg Config
}

// New validates cfg and returns a provider holding the normalized
// configuration.
func New(cfg Config) (*Provider, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	normalized, err := normalizeConfig(cfg)
	if err != nil {
		// Unreachable: cfg.Validate just passed on the same value.
		return nil, err
	}
	return &Provider{cfg: normalized}, nil
}

// String formats the provider with the API key masked.
func (p *Provider) String() string { return p.cfg.String() }

// GoString formats the provider with the API key masked.
func (p *Provider) GoString() string { return p.cfg.GoString() }

// ModelSourceRequest is the model-source request body the pinned SuperPlane
// image accepts. It is the only place the package returns the API key: it
// is the body sent to SuperPlane.
type ModelSourceRequest struct {
	Source  string `json:"source"`
	APIKey  string `json:"apiKey"`
	BaseURL string `json:"baseUrl"`
	APIType string `json:"apiType"`
}

// ModelSource returns the model-source request body for the configured
// provider. Source is CustomSource, not the named source: the pinned
// SuperPlane image has no "kimchi" source yet, so the existing generic path
// keeps working.
func (p *Provider) ModelSource() ModelSourceRequest {
	return ModelSourceRequest{
		Source:  CustomSource,
		APIKey:  p.cfg.APIKey,
		BaseURL: p.cfg.BaseURL,
		APIType: APIType,
	}
}

// Tags returns the request tags, deduplicated in configuration order, for
// the body tags list.
func (p *Provider) Tags() []string {
	tags := make([]string, len(p.cfg.Tags))
	copy(tags, p.cfg.Tags)
	return tags
}

// TagsHeader returns the same tags joined with "," for the X-Tags request
// header, or "" when there are no tags.
func (p *Provider) TagsHeader() string {
	return strings.Join(p.cfg.Tags, ",")
}

// modelsResponse is the OpenAI-style catalog shape.
type modelsResponse struct {
	Data []struct {
		ID string `json:"id"`
	} `json:"data"`
}

// ListModels fetches the catalog from {baseURL}/models and returns its ids
// sorted ascending. An empty allowlist returns every id; a non-empty
// allowlist filters the result in catalog order and must name only catalog
// ids. Failures return a *CatalogError; an unknown allowlist entry returns
// a *ValidationError.
func (p *Provider) ListModels(ctx context.Context) ([]string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, p.cfg.BaseURL+"/models", nil)
	if err != nil {
		return nil, &CatalogError{Op: "models request", Err: err}
	}
	req.Header.Set("Authorization", "Bearer "+p.cfg.APIKey)
	req.Header.Set("Accept", "application/json")

	client := &http.Client{Timeout: DefaultTimeout}
	resp, err := client.Do(req)
	if err != nil {
		return nil, &CatalogError{Op: "models request", Err: err}
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, &CatalogError{Op: "models status", StatusCode: resp.StatusCode}
	}

	body, err := io.ReadAll(io.LimitReader(resp.Body, MaxResponseBytes+1))
	if err != nil {
		return nil, &CatalogError{Op: "models read", StatusCode: resp.StatusCode, Err: err}
	}
	if len(body) > MaxResponseBytes {
		return nil, &CatalogError{Op: "models read", StatusCode: resp.StatusCode,
			Err: fmt.Errorf("response body exceeds %d bytes", MaxResponseBytes)}
	}

	var parsed modelsResponse
	if err := json.Unmarshal(body, &parsed); err != nil {
		return nil, &CatalogError{Op: "models decode", StatusCode: resp.StatusCode, Err: err}
	}

	return p.filterModels(catalogIDs(parsed))
}

// catalogIDs extracts the non-empty ids from a decoded catalog response,
// deduplicates them and sorts them ascending.
func catalogIDs(res modelsResponse) []string {
	seen := make(map[string]bool, len(res.Data))
	ids := make([]string, 0, len(res.Data))
	for _, model := range res.Data {
		if model.ID == "" || seen[model.ID] {
			continue
		}
		seen[model.ID] = true
		ids = append(ids, model.ID)
	}
	sort.Strings(ids)
	return ids
}

// filterModels applies the allowlist to the sorted catalog ids: an empty
// allowlist returns the catalog unchanged, and a non-empty allowlist keeps
// the catalog's order. Every allowlist entry must exist in the catalog.
func (p *Provider) filterModels(catalog []string) ([]string, error) {
	if len(p.cfg.Models) == 0 {
		return catalog, nil
	}
	inCatalog := make(map[string]bool, len(catalog))
	for _, id := range catalog {
		inCatalog[id] = true
	}
	var missing []string
	for _, want := range p.cfg.Models {
		if !inCatalog[want] {
			missing = append(missing, want)
		}
	}
	if len(missing) > 0 {
		return nil, &ValidationError{
			Field:  "Models",
			Reason: "allowlist entries not in catalog: " + strings.Join(missing, ", "),
		}
	}
	allowed := make(map[string]bool, len(p.cfg.Models))
	for _, want := range p.cfg.Models {
		allowed[want] = true
	}
	out := make([]string, 0, len(p.cfg.Models))
	for _, id := range catalog {
		if allowed[id] {
			out = append(out, id)
		}
	}
	return out, nil
}

// normalizeConfig validates c and returns the resolved, deduplicated
// configuration.
func normalizeConfig(c Config) (Config, error) {
	if strings.TrimSpace(c.APIKey) == "" {
		return Config{}, &ValidationError{Field: "APIKey", Reason: "must not be empty or whitespace-only"}
	}
	baseURL, err := resolveBaseURL(c.BaseURL)
	if err != nil {
		return Config{}, err
	}
	models, err := normalizeModels(c.Models)
	if err != nil {
		return Config{}, err
	}
	tags, err := normalizeTags(c.Tags)
	if err != nil {
		return Config{}, err
	}
	return Config{APIKey: c.APIKey, BaseURL: baseURL, Models: models, Tags: tags}, nil
}

// resolveBaseURL validates raw and returns the base URL with trailing "/"
// characters trimmed; an empty raw value resolves to DefaultBaseURL.
func resolveBaseURL(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return DefaultBaseURL, nil
	}
	trimmed = strings.TrimRight(trimmed, "/")
	u, err := url.Parse(trimmed)
	if err != nil {
		return "", &ValidationError{Field: "BaseURL", Reason: fmt.Sprintf("%q is not a valid URL: %v", trimmed, err)}
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return "", &ValidationError{Field: "BaseURL", Reason: fmt.Sprintf("scheme must be http or https, got %q", u.Scheme)}
	}
	if u.Host == "" {
		return "", &ValidationError{Field: "BaseURL", Reason: fmt.Sprintf("host must not be empty in %q", trimmed)}
	}
	return trimmed, nil
}

// normalizeModels validates and deduplicates the allowlist entries in order,
// rejecting entries that are empty after trimming.
func normalizeModels(models []string) ([]string, error) {
	seen := make(map[string]bool, len(models))
	out := make([]string, 0, len(models))
	for _, model := range models {
		trimmed := strings.TrimSpace(model)
		if trimmed == "" {
			return nil, &ValidationError{Field: "Models", Reason: "entries must not be empty"}
		}
		if !seen[trimmed] {
			seen[trimmed] = true
			out = append(out, trimmed)
		}
	}
	return out, nil
}

// reservedTagKeys are the tag keys Kimchi reserves for its own use.
var reservedTagKeys = map[string]bool{
	"model":          true,
	"phase":          true,
	"kimchi-request": true,
}

// normalizeTags validates the tag list and returns the deduplicated tags
// in first-occurrence order, rejecting lists longer than MaxTags after
// deduplication.
func normalizeTags(tags []string) ([]string, error) {
	seen := make(map[string]bool, len(tags))
	out := make([]string, 0, len(tags))
	for _, tag := range tags {
		key, value, err := splitTag(tag)
		if err != nil {
			return nil, &ValidationError{Field: "Tags", Reason: fmt.Sprintf("%q: %v", tag, err)}
		}
		if err := validateTagPart("key", key, false); err != nil {
			return nil, &ValidationError{Field: "Tags", Reason: fmt.Sprintf("%q: %v", tag, err)}
		}
		if err := validateTagPart("value", value, true); err != nil {
			return nil, &ValidationError{Field: "Tags", Reason: fmt.Sprintf("%q: %v", tag, err)}
		}
		if reservedTagKeys[key] {
			return nil, &ValidationError{Field: "Tags", Reason: fmt.Sprintf("%q: key %q is reserved by Kimchi", tag, key)}
		}
		if !seen[tag] {
			seen[tag] = true
			out = append(out, tag)
		}
	}
	if len(out) > MaxTags {
		return nil, &ValidationError{Field: "Tags", Reason: fmt.Sprintf("%d tags after deduplication exceeds the maximum of %d", len(out), MaxTags)}
	}
	return out, nil
}

// splitTag splits a key:value tag, requiring exactly one ":" separator.
func splitTag(tag string) (key, value string, err error) {
	i := strings.Index(tag, ":")
	if i < 0 {
		return "", "", fmt.Errorf("missing ':' separator")
	}
	key, value = tag[:i], tag[i+1:]
	if strings.Contains(value, ":") {
		return "", "", fmt.Errorf("more than one ':' separator")
	}
	return key, value, nil
}

// validateTagPart checks one half of a key:value tag: 1-64 characters,
// starting and ending with an alphanumeric character, and an interior of
// letters, digits, ".", "_" and "-" (a value also allows "@" inside).
func validateTagPart(name, s string, allowAt bool) error {
	runes := []rune(s)
	if len(runes) < 1 || len(runes) > 64 {
		return fmt.Errorf("%s must be 1-64 characters long", name)
	}
	if !isAlphanumeric(runes[0]) || !isAlphanumeric(runes[len(runes)-1]) {
		return fmt.Errorf("%s must start and end with an alphanumeric character", name)
	}
	if len(runes) >= 2 {
		for _, r := range runes[1 : len(runes)-1] {
			if !isTagInteriorRune(r, allowAt) {
				return fmt.Errorf("%s contains the invalid character %q", name, r)
			}
		}
	}
	return nil
}

func isAlphanumeric(r rune) bool {
	return r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9'
}

func isTagInteriorRune(r rune, allowAt bool) bool {
	switch {
	case isAlphanumeric(r):
		return true
	case r == '.' || r == '_' || r == '-':
		return true
	case allowAt && r == '@':
		return true
	}
	return false
}
