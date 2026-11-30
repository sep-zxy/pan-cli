package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"

	"pansou/config"
	"pansou/model"
	"pansou/plugin"
	"pansou/service"
	"pansou/util"
)

type request struct {
	model.SearchRequest
	Operation string `json:"operation"`
}

func run(req request) (any, error) {
	config.Init()
	util.InitHTTPClient()
	manager := plugin.NewPluginManager()
	if len(req.Plugins) > 0 {
		manager.RegisterGlobalPluginsWithFilter(req.Plugins)
	} else {
		manager.RegisterAllGlobalPlugins()
	}
	registered := make(map[string]bool)
	for _, p := range manager.GetPlugins() {
		registered[strings.ToLower(p.Name())] = true
	}
	if len(registered) == 0 {
		return nil, errors.New("no PanSou plugins were registered")
	}
	for _, name := range req.Plugins {
		if !registered[strings.ToLower(name)] {
			return nil, fmt.Errorf("unavailable PanSou plugin: %q", name)
		}
	}
	if req.Operation == "health" {
		return map[string]int{"plugins": len(registered)}, nil
	}
	if req.Operation != "search" || strings.TrimSpace(req.Keyword) == "" {
		return nil, errors.New("expected a search operation with a keyword")
	}
	if req.SourceType != "plugin" && req.SourceType != "all" {
		return nil, errors.New("expected src=plugin or src=all")
	}
	if req.SourceType == "plugin" && len(req.Plugins) == 0 {
		return nil, errors.New("plugin-only search requires a plugin list")
	}
	if req.SourceType == "all" && req.Channels == nil {
		req.Channels = strings.Split(defaultChannels, ",")
	}
	plugin.InitAsyncPluginSystem()
	engine := service.NewSearchService(manager)
	return engine.Search(req.Keyword, req.Channels, 8, false, "merged_by_type", req.SourceType,
		req.Plugins, []string{"baidu", "quark"}, nil)
}

func main() {
	output := os.Stdout
	os.Stdout = os.Stderr
	var req request
	var data any
	err := json.NewDecoder(io.LimitReader(os.Stdin, 64<<10)).Decode(&req)
	if err == nil {
		data, err = run(req)
	}
	response := model.NewSuccessResponse(data)
	if err != nil {
		response = model.NewErrorResponse(400, err.Error())
	}
	if err := json.NewEncoder(output).Encode(response); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
