package main

import (
	"embed"
	"io/fs"
	"net/http"

	"github.com/gin-gonic/gin"
)

// The browser UI is compiled into the binary, so the gateway image needs no extra files.
//
//go:embed web
var webFiles embed.FS

// securityHeaders keeps the page to its own scripts and styles and to calls back to this origin.
func securityHeaders() gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Header("Content-Security-Policy",
			"default-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
		c.Header("X-Content-Type-Options", "nosniff")
		c.Header("Referrer-Policy", "no-referrer")
		c.Next()
	}
}

// mountUI serves GET / (the page) and GET /static/* (its script and stylesheet).
func mountUI(r *gin.Engine) {
	sub, err := fs.Sub(webFiles, "web")
	if err != nil {
		panic(err)
	}
	page, err := fs.ReadFile(sub, "index.html")
	if err != nil {
		panic(err)
	}
	ui := r.Group("/", securityHeaders())
	ui.GET("/", func(c *gin.Context) {
		c.Header("Cache-Control", "no-cache")
		c.Data(http.StatusOK, "text/html; charset=utf-8", page)
	})
	static, err := fs.Sub(sub, "static")
	if err != nil {
		panic(err)
	}
	ui.StaticFS("/static", http.FS(static))
}
