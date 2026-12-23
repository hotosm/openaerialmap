package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/hotosm/openaerialmap/backend/tilepack-api/internal/stac"
)

func TestCanonicalTilepackAsset(t *testing.T) {
	tests := []struct {
		name        string
		format      string
		href        string
		fileSize    int64
		maxZoom     int
		wantType    string
		wantTitle   string
		wantHasSize bool
	}{
		{
			name:        "mbtiles with size",
			format:      "mbtiles",
			href:        "https://example.test/item.mbtiles",
			fileSize:    12345,
			maxZoom:     19,
			wantType:    "application/vnd.mbtiles",
			wantTitle:   "MBTILES archive",
			wantHasSize: true,
		},
		{
			name:        "pmtiles without size",
			format:      "pmtiles",
			href:        "https://example.test/item.pmtiles",
			fileSize:    0,
			maxZoom:     18,
			wantType:    "application/vnd.pmtiles",
			wantTitle:   "PMTILES archive",
			wantHasSize: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			asset := canonicalTilepackAsset(tt.format, tt.href, tt.fileSize, tt.maxZoom)

			if asset.Href != tt.href {
				t.Fatalf("Href = %q, want %q", asset.Href, tt.href)
			}
			if asset.Type != tt.wantType {
				t.Fatalf("Type = %q, want %q", asset.Type, tt.wantType)
			}
			if asset.Title != tt.wantTitle {
				t.Fatalf("Title = %q, want %q", asset.Title, tt.wantTitle)
			}
			if len(asset.Roles) != 1 || asset.Roles[0] != "tiles" {
				t.Fatalf("Roles = %#v, want [\"tiles\"]", asset.Roles)
			}
			if asset.MinZoom == nil || *asset.MinZoom != 0 {
				t.Fatalf("MinZoom = %v, want 0", asset.MinZoom)
			}
			if asset.MaxZoom == nil || *asset.MaxZoom != tt.maxZoom {
				t.Fatalf("MaxZoom = %v, want %d", asset.MaxZoom, tt.maxZoom)
			}
			if tt.wantHasSize {
				if asset.FileSize != tt.fileSize {
					t.Fatalf("FileSize = %d, want %d", asset.FileSize, tt.fileSize)
				}
			} else if asset.FileSize != 0 {
				t.Fatalf("FileSize = %d, want 0 when size is not positive", asset.FileSize)
			}
		})
	}
}

func TestTilepackAssetMatchesCanonical(t *testing.T) {
	canonical := canonicalTilepackAsset("pmtiles", "https://example.test/item.pmtiles", 123, 19)

	tests := []struct {
		name     string
		existing stac.ItemAsset
		want     bool
	}{
		{
			name: "exact match",
			existing: stac.ItemAsset{
				Href:     canonical.Href,
				Type:     canonical.Type,
				Roles:    []string{"tiles"},
				Title:    canonical.Title,
				FileSize: canonical.FileSize,
				ProjCode: canonical.ProjCode,
				MinZoom:  canonical.MinZoom,
				MaxZoom:  canonical.MaxZoom,
			},
			want: true,
		},
		{
			name: "missing file size",
			existing: stac.ItemAsset{
				Href:     canonical.Href,
				Type:     canonical.Type,
				Roles:    []string{"tiles"},
				Title:    canonical.Title,
				ProjCode: canonical.ProjCode,
				MinZoom:  canonical.MinZoom,
				MaxZoom:  canonical.MaxZoom,
			},
			want: false,
		},
		{
			name: "missing min zoom",
			existing: stac.ItemAsset{
				Href:     canonical.Href,
				Type:     canonical.Type,
				Roles:    []string{"tiles"},
				Title:    canonical.Title,
				FileSize: canonical.FileSize,
				ProjCode: canonical.ProjCode,
				MaxZoom:  canonical.MaxZoom,
			},
			want: false,
		},
		{
			name: "missing max zoom",
			existing: stac.ItemAsset{
				Href:     canonical.Href,
				Type:     canonical.Type,
				Roles:    []string{"tiles"},
				Title:    canonical.Title,
				FileSize: canonical.FileSize,
				ProjCode: canonical.ProjCode,
				MinZoom:  canonical.MinZoom,
			},
			want: false,
		},
		{
			name: "roles mismatch",
			existing: stac.ItemAsset{
				Href:     canonical.Href,
				Type:     canonical.Type,
				Roles:    []string{"data"},
				Title:    canonical.Title,
				FileSize: canonical.FileSize,
				ProjCode: canonical.ProjCode,
				MinZoom:  canonical.MinZoom,
				MaxZoom:  canonical.MaxZoom,
			},
			want: false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := tilepackAssetMatchesCanonical(tt.existing, canonical)
			if got != tt.want {
				t.Fatalf("tilepackAssetMatchesCanonical() = %v, want %v", got, tt.want)
			}
		})
	}
}

func TestTilepackAssetMatchesCanonical_MixedDecodedNumericTypes(t *testing.T) {
	canonical := canonicalTilepackAsset("pmtiles", "https://example.test/item.pmtiles", 4096, 19)

	var existing stac.ItemAsset
	if err := json.Unmarshal([]byte(`{
		"href":"https://example.test/item.pmtiles",
		"type":"application/vnd.pmtiles",
		"roles":["tiles"],
		"title":"PMTILES archive",
		"file:size":"4096",
		"proj:code":3857.0,
		"minzoom":0,
		"maxzoom":"19"
	}`), &existing); err != nil {
		t.Fatalf("json.Unmarshal() error = %v", err)
	}

	if !tilepackAssetMatchesCanonical(existing, canonical) {
		t.Fatal("tilepackAssetMatchesCanonical() = false, want true")
	}
}

func TestDeriveAutoMaxZoom(t *testing.T) {
	tests := []struct {
		name string
		gsd  float64
		want int
	}{
		{name: "default for missing gsd", gsd: 0, want: 18},
		{name: "negative gsd", gsd: -1, want: 18},
		{name: "10cm gsd", gsd: 0.1, want: 21},
		{name: "30cm gsd", gsd: 0.3, want: 19},
		{name: "1m gsd", gsd: 1, want: 17},
		{name: "very coarse clamps to 0", gsd: 1_000_000, want: 0},
		{name: "very fine clamps to 22", gsd: 0.000001, want: 22},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := deriveAutoMaxZoom(tt.gsd)
			if got != tt.want {
				t.Fatalf("deriveAutoMaxZoom(%v) = %d, want %d", tt.gsd, got, tt.want)
			}
		})
	}
}

func TestParseZooms(t *testing.T) {
	tests := []struct {
		name       string
		min        string
		max        string
		wantMin    int
		wantMax    int
		wantErrMsg string
	}{
		{name: "default zooms", min: "", max: "", wantMin: 0, wantMax: 0},
		{name: "explicit valid range", min: "3", max: "8", wantMin: 3, wantMax: 8},
		{name: "missing max", min: "3", max: "", wantErrMsg: "min_zoom and max_zoom must both be set"},
		{name: "invalid min", min: "x", max: "8", wantErrMsg: "min_zoom must be an integer"},
		{name: "invalid max", min: "3", max: "x", wantErrMsg: "max_zoom must be an integer"},
		{name: "min greater than max", min: "9", max: "8", wantErrMsg: "zoom must be 0..24 and min<=max"},
		{name: "out of range", min: "0", max: "25", wantErrMsg: "zoom must be 0..24 and min<=max"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			gotMin, gotMax, err := parseZooms(tt.min, tt.max)
			if tt.wantErrMsg != "" {
				if err == nil {
					t.Fatalf("parseZooms(%q, %q) expected error %q", tt.min, tt.max, tt.wantErrMsg)
				}
				if err.Error() != tt.wantErrMsg {
					t.Fatalf("error = %q, want %q", err.Error(), tt.wantErrMsg)
				}
				return
			}
			if err != nil {
				t.Fatalf("parseZooms(%q, %q) unexpected error: %v", tt.min, tt.max, err)
			}
			if gotMin != tt.wantMin || gotMax != tt.wantMax {
				t.Fatalf("got (%d, %d), want (%d, %d)", gotMin, gotMax, tt.wantMin, tt.wantMax)
			}
		})
	}
}

func TestBearerToken(t *testing.T) {
	tests := []struct {
		name      string
		header    string
		wantToken string
		wantOK    bool
	}{
		{name: "valid", header: "Bearer abc123", wantToken: "abc123", wantOK: true},
		{name: "valid with extra spaces", header: "Bearer   abc123   ", wantToken: "abc123", wantOK: true},
		{name: "wrong prefix", header: "Token abc123", wantToken: "", wantOK: false},
		{name: "missing token", header: "Bearer   ", wantToken: "", wantOK: false},
		{name: "empty", header: "", wantToken: "", wantOK: false},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			gotToken, gotOK := bearerToken(tt.header)
			if gotOK != tt.wantOK || gotToken != tt.wantToken {
				t.Fatalf("bearerToken(%q) = (%q, %v), want (%q, %v)", tt.header, gotToken, gotOK, tt.wantToken, tt.wantOK)
			}
		})
	}
}

func TestRoutes_Healthz(t *testing.T) {
	h := &Handler{}
	rr := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)

	h.Routes().ServeHTTP(rr, req)

	if rr.Code != http.StatusOK {
		t.Fatalf("status = %d, want %d", rr.Code, http.StatusOK)
	}
	if strings.TrimSpace(rr.Body.String()) != "ok" {
		t.Fatalf("body = %q, want %q", rr.Body.String(), "ok")
	}
}

func TestCORS_PreflightAndPublic(t *testing.T) {
	h := &Handler{}

	// OPTIONS preflight on the public trigger endpoint.
	rr := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodOptions, "/tilepacks/abc123?format=pmtiles", nil)
	req.Header.Set("Origin", "https://openaerialmap.hotosm.org")
	h.Routes().ServeHTTP(rr, req)

	if rr.Code != http.StatusNoContent {
		t.Fatalf("preflight status = %d, want %d", rr.Code, http.StatusNoContent)
	}
	if got := rr.Header().Get("Access-Control-Allow-Origin"); got != "*" {
		t.Fatalf("preflight Allow-Origin = %q, want %q", got, "*")
	}
	if got := rr.Header().Get("Access-Control-Allow-Methods"); !strings.Contains(got, "POST") {
		t.Fatalf("preflight Allow-Methods = %q, want to contain POST", got)
	}

	// A POST that hits an early validation path still emits CORS
	// headers so the browser can read the JSON error body.
	rr = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/tilepacks/bad$id?format=pmtiles", nil)
	h.Routes().ServeHTTP(rr, req)
	if got := rr.Header().Get("Access-Control-Allow-Origin"); got != "*" {
		t.Fatalf("post Allow-Origin = %q, want %q", got, "*")
	}
}

func TestCORS_NotAppliedToInternalRoutes(t *testing.T) {
	h := &Handler{}
	rr := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/internal/items/abc/assets", strings.NewReader("{}"))
	h.Routes().ServeHTTP(rr, req)
	if got := rr.Header().Get("Access-Control-Allow-Origin"); got != "" {
		t.Fatalf("internal Allow-Origin = %q, want empty (internal routes must not enable CORS)", got)
	}
}

func TestPostTilepack_EarlyValidationPaths(t *testing.T) {
	tests := []struct {
		name       string
		url        string
		wantStatus int
		wantMsg    string
	}{
		{
			name:       "invalid stac id",
			url:        "/tilepacks/bad$id?format=pmtiles",
			wantStatus: http.StatusBadRequest,
			wantMsg:    "invalid stac id",
		},
		{
			name:       "invalid format",
			url:        "/tilepacks/valid_id-123?format=zip",
			wantStatus: http.StatusBadRequest,
			wantMsg:    "format must be pmtiles or mbtiles",
		},
		{
			name:       "missing max zoom",
			url:        "/tilepacks/valid_id-123?format=pmtiles&min_zoom=1",
			wantStatus: http.StatusBadRequest,
			wantMsg:    "min_zoom and max_zoom must both be set",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			h := &Handler{}
			rr := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodPost, tt.url, nil)

			h.Routes().ServeHTTP(rr, req)

			if rr.Code != tt.wantStatus {
				t.Fatalf("status = %d, want %d", rr.Code, tt.wantStatus)
			}
			var resp response
			if err := json.NewDecoder(rr.Body).Decode(&resp); err != nil {
				t.Fatalf("decode response: %v", err)
			}
			if resp.Message != tt.wantMsg {
				t.Fatalf("message = %q, want %q", resp.Message, tt.wantMsg)
			}
		})
	}
}

func TestPostTilepack_ExplicitZeroZoomsAreCustom(t *testing.T) {
	canonicalJobs := &fakeJobs{}
	canonicalStore := newFakeStore()
	canonicalHandler, _ := newTestHandler(canonicalJobs, canonicalStore)
	canonicalResponse := httptest.NewRecorder()
	canonicalRequest := httptest.NewRequest(http.MethodPost,
		"/tilepacks/67ac270a43f18e3e3665bef7?format=pmtiles", nil)
	canonicalHandler.Routes().ServeHTTP(canonicalResponse, canonicalRequest)
	if canonicalResponse.Code != http.StatusAccepted ||
		len(canonicalJobs.created) != 1 || len(canonicalStore.keyArgs) != 1 ||
		!canonicalStore.keyArgs[0].canonical || !canonicalJobs.created[0].Canonical {
		t.Fatalf("omitted zooms did not remain canonical")
	}
	jobs := &fakeJobs{}
	store := newFakeStore()
	h, _ := newTestHandler(jobs, store)
	rr := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost,
		"/tilepacks/67ac270a43f18e3e3665bef7?format=pmtiles&min_zoom=0&max_zoom=0", nil)
	h.Routes().ServeHTTP(rr, req)
	if rr.Code != http.StatusAccepted || len(jobs.created) != 1 {
		t.Fatalf("got status %d and %d jobs, want 202 and one job", rr.Code, len(jobs.created))
	}
	if len(store.keyArgs) != 1 || store.keyArgs[0].canonical {
		t.Fatalf("key args = %#v, want explicit custom zooms", store.keyArgs)
	}
	if jobs.created[0].Canonical || jobs.created[0].MinZoom != 0 || jobs.created[0].MaxZoom != 0 {
		t.Fatalf("job spec = %#v, want custom 0..0", jobs.created[0])
	}
}
func TestClientIP(t *testing.T) {
	tests := []struct {
		name       string
		xff        string
		remoteAddr string
		want       string
	}{
		{
			name:       "uses first x-forwarded-for entry",
			xff:        "203.0.113.9, 10.0.0.1",
			remoteAddr: "192.0.2.1:54321",
			want:       "203.0.113.9",
		},
		{
			name:       "uses single x-forwarded-for value with spaces",
			xff:        "   203.0.113.11   ",
			remoteAddr: "192.0.2.1:54321",
			want:       "203.0.113.11",
		},
		{
			name:       "falls back to remote host",
			xff:        "",
			remoteAddr: "192.0.2.77:8080",
			want:       "192.0.2.77",
		},
		{
			name:       "returns raw remote addr on split failure",
			xff:        "",
			remoteAddr: "not-a-host-port",
			want:       "not-a-host-port",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/", nil)
			req.Header.Set("X-Forwarded-For", tt.xff)
			req.RemoteAddr = tt.remoteAddr
			got := clientIP(req)
			if got != tt.want {
				t.Fatalf("clientIP() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestDeletedItemIsRefused(t *testing.T) {
	jobs := &fakeJobs{}
	h, _ := newTestHandler(jobs, newFakeStore())
	item := packableItem()
	// A deleted Item keeps serving tiles until its purge (ADR 0012), but
	// nothing new should be built for it.
	item.Properties = map[string]any{"expires": "2026-12-23T10:00:00Z"}
	h.stac = &fakeCatalogue{item: item}

	code, resp := post(t, h)

	if code != http.StatusConflict {
		t.Fatalf("status = %d, want %d", code, http.StatusConflict)
	}
	if resp.Message != "stac item is deleted" {
		t.Fatalf("message = %q, want %q", resp.Message, "stac item is deleted")
	}
	if len(jobs.created) != 0 {
		t.Fatalf("created %d jobs, want none", len(jobs.created))
	}
}
