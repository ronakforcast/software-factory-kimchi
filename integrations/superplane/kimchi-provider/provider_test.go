package kimchiprovider

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"
)

const testAPIKey = "sk-test-kimchi-key"

// catalogBody is an unsorted catalog with a duplicate id and an empty id.
const catalogBody = `{"data":[{"id":"zeta-2"},{"id":"alpha-1"},{"id":"alpha-1"},{"id":"mid-3"},{"id":""},{"id":"beta-4"}]}`

// catalogSorted is the expected result of reading catalogBody.
var catalogSorted = []string{"alpha-1", "beta-4", "mid-3", "zeta-2"}

func catalogHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprint(w, catalogBody)
}

func mustNew(t *testing.T, cfg Config) *Provider {
	t.Helper()
	p, err := New(cfg)
	if err != nil {
		t.Fatalf("New(%v) error = %v", cfg, err)
	}
	return p
}

// recordedRequest captures the shape of the last request a server received.
type recordedRequest struct {
	Method string
	Path   string
	Auth   string
	Accept string
}

func startServer(t *testing.T, h func(w http.ResponseWriter, r *http.Request)) (*httptest.Server, *recordedRequest) {
	t.Helper()
	rec := &recordedRequest{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rec.Method = r.Method
		rec.Path = r.URL.Path
		rec.Auth = r.Header.Get("Authorization")
		rec.Accept = r.Header.Get("Accept")
		h(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv, rec
}

func TestProviderDefaults(t *testing.T) {
	tests := []struct {
		name string
		got  interface{}
		want interface{}
	}{
		{"SourceName", SourceName, "kimchi"},
		{"DisplayName", DisplayName, "Kimchi"},
		{"APIType", APIType, "openai-compatible"},
		{"DefaultBaseURL", DefaultBaseURL, "https://llm.kimchi.dev/openai/v1"},
		{"CustomSource", CustomSource, "custom"},
		{"DefaultTimeout", DefaultTimeout, 15 * time.Second},
		{"MaxResponseBytes", MaxResponseBytes, 1 << 20},
		{"MaxTags", MaxTags, 10},
	}
	for _, tt := range tests {
		if !reflect.DeepEqual(tt.got, tt.want) {
			t.Errorf("%s = %v, want %v", tt.name, tt.got, tt.want)
		}
	}

	// A config with only an API key resolves to the default base URL.
	p := mustNew(t, Config{APIKey: testAPIKey})
	if got := p.ModelSource().BaseURL; got != DefaultBaseURL {
		t.Errorf("resolved BaseURL = %q, want %q", got, DefaultBaseURL)
	}
}

func TestModelSourceRequest(t *testing.T) {
	p := mustNew(t, Config{APIKey: testAPIKey})

	req := p.ModelSource()
	if req.Source != CustomSource {
		t.Errorf("Source = %q, want %q (the generic source the pinned image accepts)", req.Source, CustomSource)
	}
	if req.BaseURL != DefaultBaseURL {
		t.Errorf("BaseURL = %q, want %q", req.BaseURL, DefaultBaseURL)
	}
	if req.APIType != "openai-compatible" {
		t.Errorf("APIType = %q, want %q", req.APIType, "openai-compatible")
	}
	if req.APIKey != testAPIKey {
		t.Errorf("APIKey = %q, want the configured key", req.APIKey)
	}

	// json.Marshal round-trips to the four lower-camel keys.
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatalf("json.Marshal() error = %v", err)
	}
	var decoded map[string]interface{}
	if err := json.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("json.Unmarshal() error = %v", err)
	}
	want := map[string]interface{}{
		"source":  "custom",
		"apiKey":  testAPIKey,
		"baseUrl": DefaultBaseURL,
		"apiType": "openai-compatible",
	}
	if !reflect.DeepEqual(decoded, want) {
		t.Errorf("marshalled body = %v, want %v", decoded, want)
	}

	// A base URL override with a trailing slash appears trimmed.
	p2 := mustNew(t, Config{APIKey: testAPIKey, BaseURL: "http://localhost:9999/"})
	if got := p2.ModelSource().BaseURL; got != "http://localhost:9999" {
		t.Errorf("trimmed BaseURL = %q, want %q", got, "http://localhost:9999")
	}
}

func TestConfigValidation(t *testing.T) {
	elevenTags := make([]string, 11)
	for i := range elevenTags {
		elevenTags[i] = fmt.Sprintf("tag%d:value%d", i, i)
	}

	tests := []struct {
		name      string
		cfg       Config
		wantField string // empty means the config must validate
	}{
		{"minimal valid", Config{APIKey: testAPIKey}, ""},
		{"valid with everything", Config{APIKey: testAPIKey, BaseURL: "https://llm.example.com/v1", Models: []string{"m1"}, Tags: []string{"team:factory"}}, ""},
		{"empty key", Config{}, "APIKey"},
		{"whitespace key", Config{APIKey: "   \t "}, "APIKey"},
		{"ftp scheme", Config{APIKey: testAPIKey, BaseURL: "ftp://models.example.com"}, "BaseURL"},
		{"missing host", Config{APIKey: testAPIKey, BaseURL: "https://"}, "BaseURL"},
		{"malformed tag", Config{APIKey: testAPIKey, Tags: []string{"noseparator"}}, "Tags"},
		{"reserved tag", Config{APIKey: testAPIKey, Tags: []string{"model:gpt"}}, "Tags"},
		{"eleven tags", Config{APIKey: testAPIKey, Tags: elevenTags}, "Tags"},
		{"empty model entry", Config{APIKey: testAPIKey, Models: []string{"m1", "  "}}, "Models"},
	}
	for _, tt := range tests {
		err := tt.cfg.Validate()
		if tt.wantField == "" {
			if err != nil {
				t.Errorf("%s: Validate() error = %v, want nil", tt.name, err)
			}
			continue
		}
		if err == nil {
			t.Errorf("%s: Validate() = nil, want a *ValidationError", tt.name)
			continue
		}
		var ve *ValidationError
		if !errors.As(err, &ve) {
			t.Errorf("%s: Validate() error type = %T, want *ValidationError", tt.name, err)
			continue
		}
		if ve.Field != tt.wantField {
			t.Errorf("%s: ValidationError.Field = %q, want %q", tt.name, ve.Field, tt.wantField)
		}
		if _, err := New(tt.cfg); err == nil {
			t.Errorf("%s: New() = nil error, want error", tt.name)
		}
	}
}

func TestListModels(t *testing.T) {
	t.Run("catalog sorted, deduplicated, request shape", func(t *testing.T) {
		srv, rec := startServer(t, catalogHandler)
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

		got, err := p.ListModels(context.Background())
		if err != nil {
			t.Fatalf("ListModels() error = %v", err)
		}
		if !reflect.DeepEqual(got, catalogSorted) {
			t.Errorf("ListModels() = %v, want %v", got, catalogSorted)
		}
		if rec.Method != http.MethodGet {
			t.Errorf("request method = %q, want GET", rec.Method)
		}
		if rec.Path != "/models" {
			t.Errorf("request path = %q, want %q", rec.Path, "/models")
		}
		if rec.Auth != "Bearer "+testAPIKey {
			t.Errorf("Authorization header = %q, want %q", rec.Auth, "Bearer "+testAPIKey)
		}
		if rec.Accept != "application/json" {
			t.Errorf("Accept header = %q, want %q", rec.Accept, "application/json")
		}
	})

	t.Run("empty allowlist returns every catalog id", func(t *testing.T) {
		srv, _ := startServer(t, catalogHandler)
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

		got, err := p.ListModels(context.Background())
		if err != nil {
			t.Fatalf("ListModels() error = %v", err)
		}
		if !reflect.DeepEqual(got, catalogSorted) {
			t.Errorf("ListModels() = %v, want %v", got, catalogSorted)
		}
	})

	t.Run("allowlist result follows catalog order", func(t *testing.T) {
		srv, _ := startServer(t, catalogHandler)
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL, Models: []string{"zeta-2", "alpha-1"}})

		got, err := p.ListModels(context.Background())
		if err != nil {
			t.Fatalf("ListModels() error = %v", err)
		}
		want := []string{"alpha-1", "zeta-2"} // catalog (sorted) order, not allowlist order
		if !reflect.DeepEqual(got, want) {
			t.Errorf("ListModels() = %v, want %v", got, want)
		}
	})

	t.Run("unknown allowlist id is a validation error", func(t *testing.T) {
		srv, _ := startServer(t, catalogHandler)
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL, Models: []string{"alpha-1", "nope-model"}})

		_, err := p.ListModels(context.Background())
		if err == nil {
			t.Fatal("ListModels() = nil error, want a *ValidationError")
		}
		var ve *ValidationError
		if !errors.As(err, &ve) {
			t.Fatalf("error type = %T, want *ValidationError", err)
		}
		if !strings.Contains(err.Error(), "nope-model") {
			t.Errorf("error %q does not name the missing id", err)
		}
	})

	t.Run("non-200 status returns a catalog error", func(t *testing.T) {
		for _, status := range []int{http.StatusUnauthorized, http.StatusInternalServerError} {
			srv, _ := startServer(t, func(w http.ResponseWriter, r *http.Request) {
				http.Error(w, fmt.Sprintf("status %d body", status), status)
			})
			p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

			models, err := p.ListModels(context.Background())
			if err == nil {
				t.Fatalf("status %d: ListModels() = %v, want an error", status, models)
			}
			var ce *CatalogError
			if !errors.As(err, &ce) {
				t.Fatalf("status %d: error type = %T, want *CatalogError", status, err)
			}
			if ce.StatusCode != status {
				t.Errorf("status %d: StatusCode = %d", status, ce.StatusCode)
			}
		}
	})

	t.Run("malformed body returns a catalog error", func(t *testing.T) {
		srv, _ := startServer(t, func(w http.ResponseWriter, r *http.Request) {
			fmt.Fprint(w, `{"data": [not-json`)
		})
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

		_, err := p.ListModels(context.Background())
		if err == nil {
			t.Fatal("ListModels() = nil error, want a *CatalogError")
		}
		var ce *CatalogError
		if !errors.As(err, &ce) {
			t.Fatalf("error type = %T, want *CatalogError", err)
		}
		if ce.StatusCode != http.StatusOK {
			t.Errorf("StatusCode = %d, want %d", ce.StatusCode, http.StatusOK)
		}
	})

	t.Run("oversized body returns a catalog error", func(t *testing.T) {
		srv, _ := startServer(t, func(w http.ResponseWriter, r *http.Request) {
			w.Write([]byte(strings.Repeat("x", MaxResponseBytes+1)))
		})
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

		_, err := p.ListModels(context.Background())
		if err == nil {
			t.Fatal("ListModels() = nil error, want a *CatalogError")
		}
		var ce *CatalogError
		if !errors.As(err, &ce) {
			t.Fatalf("error type = %T, want *CatalogError", err)
		}
	})

	t.Run("deadline exceeded returns a catalog error wrapping the cause", func(t *testing.T) {
		srv, _ := startServer(t, func(w http.ResponseWriter, r *http.Request) {
			time.Sleep(300 * time.Millisecond)
			fmt.Fprint(w, catalogBody)
		})
		p := mustNew(t, Config{APIKey: testAPIKey, BaseURL: srv.URL})

		ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
		defer cancel()
		_, err := p.ListModels(ctx)
		if err == nil {
			t.Fatal("ListModels() = nil error, want a *CatalogError")
		}
		var ce *CatalogError
		if !errors.As(err, &ce) {
			t.Fatalf("error type = %T, want *CatalogError", err)
		}
		if ce.StatusCode != 0 {
			t.Errorf("StatusCode = %d, want 0 (no response arrived)", ce.StatusCode)
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("errors.Is(err, context.DeadlineExceeded) = false for %v", err)
		}
	})
}

func TestTagValidation(t *testing.T) {
	tests := []struct {
		name  string
		tag   string
		valid bool
	}{
		{"one-character key and value", "a:b", true},
		{"64-character key and value", strings.Repeat("a", 64) + ":" + strings.Repeat("b", 64), true},
		{"65-character key", strings.Repeat("a", 65) + ":b", false},
		{"65-character value", "a:" + strings.Repeat("b", 65), false},
		{"at inside a value", "a:b@c", true},
		{"at at the start of a value", "a:@bc", false},
		{"at at the end of a value", "a:bc@", false},
		{"at inside a key", "a@b:c", false},
		{"missing separator", "ab", false},
		{"second separator", "a:b:c", false},
		{"empty key", ":b", false},
		{"empty value", "a:", false},
		{"reserved key model", "model:gpt", false},
		{"reserved key phase", "phase:build", false},
		{"reserved key kimchi-request", "kimchi-request:abc", false},
		{"reserved keys match exact lowercase only", "Model:gpt", true},
		{"dot dash underscore interior", "a.b-c_d:e.f-g_h", true},
		{"key must end alphanumeric", "ab.:c", false},
	}
	for _, tt := range tests {
		err := Config{APIKey: testAPIKey, Tags: []string{tt.tag}}.Validate()
		if tt.valid && err != nil {
			t.Errorf("%s: tag %q rejected: %v", tt.name, tt.tag, err)
		}
		if !tt.valid && err == nil {
			t.Errorf("%s: tag %q accepted, want rejected", tt.name, tt.tag)
		}
	}

	// MaxTags tags are accepted; one more unique tag is rejected.
	tenTags := make([]string, MaxTags)
	elevenTags := make([]string, MaxTags+1)
	for i := range elevenTags {
		tag := fmt.Sprintf("tag%d:value%d", i, i)
		if i < MaxTags {
			tenTags[i] = tag
		}
		elevenTags[i] = tag
	}
	if _, err := New(Config{APIKey: testAPIKey, Tags: tenTags}); err != nil {
		t.Errorf("%d tags rejected: %v", MaxTags, err)
	}
	err := Config{APIKey: testAPIKey, Tags: elevenTags}.Validate()
	if err == nil {
		t.Fatalf("%d tags accepted, want rejected", MaxTags+1)
	}
	var ve *ValidationError
	if !errors.As(err, &ve) || ve.Field != "Tags" {
		t.Errorf("eleven tags error = %v, want a Tags *ValidationError", err)
	}

	// Duplicates collapse to their first occurrence.
	p := mustNew(t, Config{APIKey: testAPIKey, Tags: []string{"a:1", "a:1", "b:2"}})
	if got, want := p.Tags(), []string{"a:1", "b:2"}; !reflect.DeepEqual(got, want) {
		t.Errorf("Tags() = %v, want %v", got, want)
	}
	if got, want := p.TagsHeader(), "a:1,b:2"; got != want {
		t.Errorf("TagsHeader() = %q, want %q", got, want)
	}
	if got, again := p.Tags(), p.Tags(); !reflect.DeepEqual(got, again) {
		t.Errorf("Tags() not deterministic: %v vs %v", got, again)
	}

	// No tags yield an empty list and an empty header.
	empty := mustNew(t, Config{APIKey: testAPIKey})
	if got := empty.Tags(); len(got) != 0 {
		t.Errorf("Tags() = %v, want empty", got)
	}
	if got := empty.TagsHeader(); got != "" {
		t.Errorf("TagsHeader() = %q, want %q", got, "")
	}
}

// secretSentinel is a distinctive API key; no formatted Config, Provider or
// error string may ever contain it. bodyMarker marks response bodies so the
// same assertion covers body bytes.
const (
	secretSentinel = "sk-kimchi-DO-NOT-LEAK-4f2a91"
	bodyMarker     = "SUPERPLANE-TEST-BODY"
)

func TestNoSecretsInOutput(t *testing.T) {
	cfg := Config{
		APIKey:  secretSentinel,
		BaseURL: "https://llm.kimchi.dev/openai/v1",
		Models:  []string{"m-a", "m-b"},
		Tags:    []string{"team:factory", "env:local"},
	}
	p := mustNew(t, cfg)

	for _, f := range []string{"%v", "%+v", "%#v", "%s"} {
		for _, out := range []string{
			fmt.Sprintf(f, cfg),
			fmt.Sprintf(f, &cfg),
			fmt.Sprintf(f, p),
		} {
			if strings.Contains(out, secretSentinel) {
				t.Errorf("formatted %q leaks the API key: %s", f, out)
			}
			if !strings.Contains(out, maskedAPIKey) {
				t.Errorf("formatted %q does not mask the API key: %s", f, out)
			}
		}
	}

	var errStrings []string
	collect := func(err error) {
		if err != nil {
			errStrings = append(errStrings, err.Error())
		}
	}

	// Validation errors from Validate and New.
	invalid := []Config{
		{},
		{APIKey: "  "},
		{APIKey: secretSentinel, BaseURL: "ftp://models.example.com"},
		{APIKey: secretSentinel, BaseURL: "https://"},
		{APIKey: secretSentinel, Tags: []string{"no-separator"}},
		{APIKey: secretSentinel, Tags: []string{"model:gpt"}},
		{APIKey: secretSentinel, Models: []string{""}},
	}
	for _, c := range invalid {
		collect(c.Validate())
		_, err := New(c)
		collect(err)
	}

	// Catalog errors whose bodies echo the key.
	badServers := []struct {
		name    string
		handler http.HandlerFunc
	}{
		{"401 body echoes the key", func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusUnauthorized)
			fmt.Fprintf(w, "unauthorized key %s %s", secretSentinel, bodyMarker)
		}},
		{"500 body echoes the key", func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusInternalServerError)
			fmt.Fprintf(w, "server error for key %s %s", secretSentinel, bodyMarker)
		}},
		{"malformed body echoes the key", func(w http.ResponseWriter, r *http.Request) {
			fmt.Fprintf(w, "%s %s is not json", secretSentinel, bodyMarker)
		}},
		{"oversized body echoes the key", func(w http.ResponseWriter, r *http.Request) {
			repeat := MaxResponseBytes/(len(secretSentinel)+len(bodyMarker)) + 64
			w.Write([]byte(strings.Repeat(secretSentinel+bodyMarker+",", repeat)))
		}},
	}
	for _, bs := range badServers {
		srv := httptest.NewServer(bs.handler)
		p := mustNew(t, Config{APIKey: secretSentinel, BaseURL: srv.URL})
		_, err := p.ListModels(context.Background())
		srv.Close()
		if err == nil {
			t.Errorf("%s: ListModels() succeeded, want an error", bs.name)
			continue
		}
		errStrings = append(errStrings, err.Error())
	}

	// Deadline error.
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(200 * time.Millisecond)
		fmt.Fprint(w, catalogBody)
	}))
	p = mustNew(t, Config{APIKey: secretSentinel, BaseURL: srv.URL})
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	_, err := p.ListModels(ctx)
	srv.Close()
	collect(err)

	// Transport failure: the server is gone.
	gone := httptest.NewServer(http.HandlerFunc(catalogHandler))
	p = mustNew(t, Config{APIKey: secretSentinel, BaseURL: gone.URL})
	gone.Close()
	_, err = p.ListModels(context.Background())
	collect(err)

	// Unknown allowlist id error.
	catalog := httptest.NewServer(http.HandlerFunc(catalogHandler))
	defer catalog.Close()
	p = mustNew(t, Config{APIKey: secretSentinel, BaseURL: catalog.URL, Models: []string{"nope"}})
	_, err = p.ListModels(context.Background())
	collect(err)

	if len(errStrings) == 0 {
		t.Fatal("no error strings collected; the test is broken")
	}
	for _, s := range errStrings {
		if strings.Contains(s, secretSentinel) {
			t.Errorf("error string leaks the API key: %s", s)
		}
		if strings.Contains(s, bodyMarker) {
			t.Errorf("error string leaks response body bytes: %s", s)
		}
	}
}
