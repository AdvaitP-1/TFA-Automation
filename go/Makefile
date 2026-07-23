.PHONY: build test clean

BINARY = tfa-core
BUILD_DIR = ../bin

build:
	go build -ldflags="-s -w" -o $(BUILD_DIR)/$(BINARY) ./cmd/tfa-core

test:
	go test ./... -v -count=1

clean:
	rm -f $(BUILD_DIR)/$(BINARY)

# Cross-compile for distribution
build-all:
	GOOS=darwin GOARCH=arm64 go build -ldflags="-s -w" -o $(BUILD_DIR)/$(BINARY)-darwin-arm64 ./cmd/tfa-core
	GOOS=darwin GOARCH=amd64 go build -ldflags="-s -w" -o $(BUILD_DIR)/$(BINARY)-darwin-amd64 ./cmd/tfa-core
	GOOS=linux  GOARCH=amd64 go build -ldflags="-s -w" -o $(BUILD_DIR)/$(BINARY)-linux-amd64  ./cmd/tfa-core
	GOOS=linux  GOARCH=arm64 go build -ldflags="-s -w" -o $(BUILD_DIR)/$(BINARY)-linux-arm64  ./cmd/tfa-core
