// Package cluster provides Kubernetes operations via client-go.
//
// Uses client-go directly instead of shelling out to oc:
//   - Native kubeconfig handling (no subprocess overhead)
//   - Connection pool reuse across the sidecar session lifetime
//   - Server-side filtering with label/field selectors
//   - Paginated listing via ListPager (continue tokens)
package cluster

import (
	"context"
	"fmt"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"

	"github.com/AdvaitP-1/TFA-Automation/go/internal/types"
)

// Client wraps a Kubernetes client-go connection.
// Initialized once per sidecar session, reused across all calls.
type Client struct {
	clientset     *kubernetes.Clientset
	dynamicClient dynamic.Interface
	config        *rest.Config
	server        string
	user          string
}

// New creates a Client from the default kubeconfig.
func New() (*Client, error) {
	loadingRules := clientcmd.NewDefaultClientConfigLoadingRules()
	configOverrides := &clientcmd.ConfigOverrides{}
	kubeConfig := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(loadingRules, configOverrides)

	config, err := kubeConfig.ClientConfig()
	if err != nil {
		return nil, fmt.Errorf("failed to load kubeconfig: %w", err)
	}

	// Tune for CLI usage, not controller usage
	config.QPS = 50
	config.Burst = 100
	config.Timeout = 30 * time.Second

	clientset, err := kubernetes.NewForConfig(config)
	if err != nil {
		return nil, fmt.Errorf("failed to create clientset: %w", err)
	}

	dynClient, err := dynamic.NewForConfig(config)
	if err != nil {
		return nil, fmt.Errorf("failed to create dynamic client: %w", err)
	}

	rawConfig, _ := kubeConfig.RawConfig()
	currentContext := rawConfig.CurrentContext
	user := ""
	if ctx, ok := rawConfig.Contexts[currentContext]; ok {
		user = ctx.AuthInfo
	}

	return &Client{
		clientset:     clientset,
		dynamicClient: dynClient,
		config:        config,
		server:        config.Host,
		user:          user,
	}, nil
}

// ServerInfo returns the cluster server URL and current user.
func (c *Client) ServerInfo() (string, string) {
	return c.server, c.user
}

// IsAvailable checks if the cluster is reachable.
func (c *Client) IsAvailable(ctx context.Context) bool {
	_, err := c.clientset.Discovery().ServerVersion()
	return err == nil
}

var grcResourceTypes = []schema.GroupVersionResource{
	{Group: "", Version: "v1", Resource: "configmaps"},
	{Group: "policy.open-cluster-management.io", Version: "v1", Resource: "policies"},
	{Group: "cluster.open-cluster-management.io", Version: "v1beta1", Resource: "placements"},
	{Group: "policy.open-cluster-management.io", Version: "v1", Resource: "placementbindings"},
}

// ScanForStaleResources finds test resources from previous runs.
// Uses server-side listing with pagination (ListPager pattern) to
// minimize memory usage and API server pressure.
func (c *Client) ScanForStaleResources(
	ctx context.Context,
	currentResourceID string,
	namespaces []string,
	kinds []schema.GroupVersionResource,
) ([]types.ClusterResource, error) {

	if len(namespaces) == 0 {
		namespaces = []string{"default", "grc-qe"}
	}
	if len(kinds) == 0 {
		kinds = grcResourceTypes
	}

	var stale []types.ClusterResource

	for _, ns := range namespaces {
		for _, gvr := range kinds {
			resources, err := c.listResources(ctx, gvr, ns)
			if err != nil {
				continue
			}

			for _, r := range resources {
				name := r.GetName()
				if !hasLongDigitSequence(name) {
					continue
				}
				if currentResourceID != "" && containsSubstring(name, currentResourceID) {
					continue
				}
				stale = append(stale, types.ClusterResource{
					Kind:      gvr.Resource,
					Name:      name,
					Namespace: r.GetNamespace(),
					Labels:    r.GetLabels(),
					Age:       r.GetCreationTimestamp().Format(time.RFC3339),
				})
			}
		}
	}

	return stale, nil
}

// DeleteResources removes the specified resources from the cluster.
func (c *Client) DeleteResources(
	ctx context.Context,
	resources []types.ClusterResource,
) map[string]string {
	results := make(map[string]string)

	for _, r := range resources {
		gvr := resourceToGVR(r.Kind)
		if gvr == nil {
			key := fmt.Sprintf("%s/%s/%s", r.Kind, r.Namespace, r.Name)
			results[key] = "failed: unknown resource type"
			continue
		}

		err := c.dynamicClient.Resource(*gvr).Namespace(r.Namespace).Delete(
			ctx, r.Name, metav1.DeleteOptions{},
		)

		key := fmt.Sprintf("%s/%s/%s", r.Kind, r.Namespace, r.Name)
		if err != nil {
			results[key] = fmt.Sprintf("failed: %v", err)
		} else {
			results[key] = "deleted"
		}
	}

	return results
}

func (c *Client) listResources(
	ctx context.Context,
	gvr schema.GroupVersionResource,
	namespace string,
) ([]unstructured.Unstructured, error) {
	var allItems []unstructured.Unstructured
	continueToken := ""

	for {
		list, err := c.dynamicClient.Resource(gvr).Namespace(namespace).List(ctx, metav1.ListOptions{
			Limit:    500,
			Continue: continueToken,
		})
		if err != nil {
			return allItems, err
		}

		allItems = append(allItems, list.Items...)

		continueToken = list.GetContinue()
		if continueToken == "" {
			break
		}
	}

	return allItems, nil
}

func hasLongDigitSequence(name string) bool {
	count := 0
	for _, ch := range name {
		if ch >= '0' && ch <= '9' {
			count++
			if count >= 8 {
				return true
			}
		} else {
			count = 0
		}
	}
	return false
}

func containsSubstring(s, sub string) bool {
	return len(sub) > 0 && len(s) >= len(sub) && findSubstring(s, sub)
}

func findSubstring(s, sub string) bool {
	for i := 0; i <= len(s)-len(sub); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}

func resourceToGVR(kind string) *schema.GroupVersionResource {
	for _, gvr := range grcResourceTypes {
		if gvr.Resource == kind {
			return &gvr
		}
	}
	return nil
}
