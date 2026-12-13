// Enqueue only Dujiao's existing price and inventory reconciliation task.
package main

import (
	"errors"
	"flag"
	"log"
	"os"
	"strconv"
	"time"

	"github.com/hibiken/asynq"
)

func main() {
	watch := flag.Bool("watch", false, "Enqueue every minute at second 15")
	flag.Parse()
	db, err := strconv.Atoi(os.Getenv("REDIS_DB"))
	if err != nil || db < 0 {
		log.Fatal("invalid REDIS_DB")
	}
	if os.Getenv("REDIS_ADDR") == "" {
		log.Fatal("missing REDIS_ADDR")
	}
	client := asynq.NewClient(asynq.RedisClientOpt{Addr: os.Getenv("REDIS_ADDR"), Password: os.Getenv("REDIS_PASSWORD"), DB: db})
	defer client.Close()
	if !*watch {
		if err := enqueue(client); err != nil {
			log.Fatal(err)
		}
		return
	}
	log.Print("Scheduling price and inventory sync at :15 each minute")
	for {
		next := time.Now().Add(-15 * time.Second).Truncate(time.Minute).Add(75 * time.Second)
		time.Sleep(time.Until(next))
		if err := enqueue(client); err != nil {
			log.Printf("sync enqueue failed: %v", err)
		}
	}
}

func enqueue(client *asynq.Client) error {
	_, err := client.Enqueue(asynq.NewTask("upstream:sync_stock", nil),
		asynq.Queue("default"), asynq.Unique(55*time.Second), asynq.MaxRetry(1),
		asynq.Timeout(45*time.Second), asynq.Retention(2*time.Minute))
	if errors.Is(err, asynq.ErrDuplicateTask) {
		log.Print("sync already queued")
		return nil
	}
	if err != nil {
		return err
	}
	log.Print("price and inventory sync queued")
	return nil
}
