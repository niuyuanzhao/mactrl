// Localized UI copy loader backed by embedded locales/zh-Hans.json.
package main

import (
	_ "embed"
	"encoding/json"
	"strings"
)

//go:embed locales/zh-Hans.json
var zhHansCatalogRaw []byte

var uiCatalog map[string]string

func init() {
	if err := json.Unmarshal(zhHansCatalogRaw, &uiCatalog); err != nil {
		panic("failed to parse embedded locales/zh-Hans.json: " + err.Error())
	}
}

// ui looks up a catalog entry by key and applies {name} placeholder substitutions.
func ui(key string, kv ...string) string {
	tmpl, ok := uiCatalog[key]
	if !ok {
		return key
	}
	if len(kv) == 0 {
		return tmpl
	}
	pairs := make([]string, 0, len(kv))
	for i := 0; i+1 < len(kv); i += 2 {
		pairs = append(pairs, "{"+kv[i]+"}", kv[i+1])
	}
	return strings.NewReplacer(pairs...).Replace(tmpl)
}
