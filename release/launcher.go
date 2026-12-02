package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	_ "embed"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

//go:embed payload.tar.gz
var payload []byte

func cacheRoot() (string, error) {
	if root := os.Getenv("PAN_CLI_CACHE_DIR"); root != "" {
		if !filepath.IsAbs(root) {
			return "", errors.New("PAN_CLI_CACHE_DIR must be an absolute path")
		}
		return root, nil
	}
	if root := os.Getenv("XDG_CACHE_HOME"); filepath.IsAbs(root) {
		return filepath.Join(root, "pan-cli"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	switch runtime.GOOS {
	case "windows":
		root := os.Getenv("LOCALAPPDATA")
		if root == "" {
			root = filepath.Join(home, "AppData", "Local")
		}
		return filepath.Join(root, "pan-cli"), nil
	case "darwin":
		return filepath.Join(home, "Library", "Caches", "pan-cli"), nil
	default:
		return filepath.Join(home, ".cache", "pan-cli"), nil
	}
}

func runtimeFiles() (python string, pansou string) {
	if runtime.GOOS == "windows" {
		return "python/python.exe", "python/pan-cli-pansou.exe"
	}
	return "python/bin/python3", "python/bin/pan-cli-pansou"
}

func unpack(dir string) error {
	contents, err := gzip.NewReader(bytes.NewReader(payload))
	if err != nil {
		return err
	}
	defer contents.Close()
	entries := tar.NewReader(contents)
	for {
		entry, err := entries.Next()
		if errors.Is(err, io.EOF) {
			// Read through gzip's checksum before marking the runtime ready.
			_, err = io.Copy(io.Discard, contents)
			return err
		}
		if err != nil {
			return err
		}
		name, err := filepath.Localize(entry.Name)
		if err != nil {
			// Native tar archives may use trailing slashes for directory names.
			name, err = filepath.Localize(filepath.ToSlash(filepath.Clean(entry.Name)))
			if err != nil {
				return err
			}
		}
		// Trusted archives still have to stay inside the staging directory.
		if name == "." {
			continue
		}
		target := filepath.Join(dir, name)
		if err := os.MkdirAll(filepath.Dir(target), 0700); err != nil {
			return err
		}
		mode := fs.FileMode(entry.Mode).Perm() & 0700
		if runtime.GOOS != "windows" && strings.HasPrefix(filepath.ToSlash(name), "python/bin/") {
			mode |= 0100
		}
		switch entry.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(target, 0700); err != nil {
				return err
			}
		case tar.TypeReg:
			file, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
			if err != nil {
				return err
			}
			_, copyErr := io.Copy(file, entries)
			if err := errors.Join(copyErr, file.Close()); err != nil {
				return err
			}
		case tar.TypeSymlink:
			if !filepath.IsLocal(filepath.Join(filepath.Dir(name), entry.Linkname)) || filepath.IsAbs(entry.Linkname) {
				return fmt.Errorf("unsafe runtime symlink %q", entry.Name)
			}
			if err := os.Symlink(entry.Linkname, target); err != nil {
				return err
			}
		case tar.TypeLink:
			link, err := filepath.Localize(entry.Linkname)
			if err != nil {
				return err
			}
			if err := os.Link(filepath.Join(dir, link), target); err != nil {
				return err
			}
		default:
			return fmt.Errorf("unexpected runtime entry %q", entry.Name)
		}
	}
}

func ready(dir string) bool {
	python, pansou := runtimeFiles()
	for _, name := range []string{"ready", python, pansou} {
		st, err := os.Stat(filepath.Join(dir, name))
		if err != nil || !st.Mode().IsRegular() {
			return false
		}
	}
	return true
}

func prepareRuntime(cache string) (string, error) {
	root := filepath.Join(cache, "runtime")
	dir := filepath.Join(root, fmt.Sprintf("%x", sha256.Sum256(payload)))
	if ready(dir) {
		return dir, nil
	}
	if err := os.MkdirAll(root, 0700); err != nil {
		return "", err
	}
	stage, err := os.MkdirTemp(root, ".extract-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(stage)
	if err := unpack(stage); err != nil {
		return "", err
	}
	if err := os.WriteFile(filepath.Join(stage, "ready"), nil, 0600); err != nil {
		return "", err
	}
	if !ready(stage) {
		return "", errors.New("embedded Python or PanSou is missing")
	}
	if err := os.Rename(stage, dir); err != nil && !ready(dir) {
		return "", err
	}
	return dir, nil
}

func run() (int, error) {
	cache, err := cacheRoot()
	if err != nil {
		return 1, err
	}
	dir, err := prepareRuntime(cache)
	if err != nil {
		return 1, fmt.Errorf("prepare bundled runtime: %w", err)
	}
	python, _ := runtimeFiles()
	args := append([]string{"-I", "-X", "utf8", "-m", "pan_cli.main"}, os.Args[1:]...)
	cmd := exec.Command(filepath.Join(dir, python), args...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	cmd.Env = append(os.Environ(), "PAN_CLI_RELEASE=1", "PAN_CLI_CACHE_DIR="+cache)
	if err := cmd.Run(); err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() >= 0 {
			return exit.ExitCode(), nil
		}
		return 1, err
	}
	return 0, nil
}

func main() {
	code, err := run()
	if err != nil {
		fmt.Fprintf(os.Stderr, "pan-cli: %s\n", err)
	}
	os.Exit(code)
}
