// PAID-ONLY-STUB: internal-dial

package main

import (
	"context"
	"log/slog"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/config"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/heartbeat"
)

// startAgentProxy is a Community Edition stub: the worker agent of the internal dial is a paid
// feature, so nothing is started, nothing listens and the heartbeat reports no agent.
func startAgentProxy(_ context.Context, _ *config.Config, _ *heartbeat.Heartbeat, _ *slog.Logger) {}
