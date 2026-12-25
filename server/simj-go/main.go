package main

import (
	"context"
	"errors"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
	_ "time/tzdata"
)

func main() {
	db, e := openDB(env("SIMJ_BASE", "/opt/simjiang-reminder"))
	if e != nil {
		log.Fatal(e)
	}
	defer db.Close()
	s := &service{db: db, send: notify}
	server := &http.Server{Addr: net.JoinHostPort(env("SIMJ_HOST", "127.0.0.1"), env("SIMJ_PORT", "8787")), Handler: s, ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 60 * time.Second, IdleTimeout: 60 * time.Second, WriteTimeout: 3 * time.Minute}
	listener, e := net.Listen("tcp", server.Addr)
	if e != nil {
		log.Fatal(e)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan struct{})
	go func() {
		defer close(done)
		if os.Getenv("SIMJ_REMINDERS") != "off" {
			s.loop(ctx)
		}
	}()
	go func() {
		log.Print("simJ Go listening on ", listener.Addr())
		if err := server.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Print("HTTP service stopped")
			stop()
		}
	}()
	<-ctx.Done()
	timeout, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	_ = server.Shutdown(timeout)
	select {
	case <-done:
	case <-timeout.Done():
	}
}
