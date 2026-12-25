package main

import (
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/mail"
	"net/smtp"
	"net/url"
	"strconv"
	"strings"
	"time"
)

func notify(channel string, c object, subject, body string) (bool, string) {
	if channel == "tg" {
		if channels(c)["telegramReady"] != true {
			return false, "Telegram 未配置"
		}
		token := str(c["botToken"])
		if strings.ContainsAny(token, "/?#\r\n") {
			return false, "Telegram 配置无效"
		}
		client := http.Client{Timeout: 15 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		resp, e := client.PostForm("https://api.telegram.org/bot"+token+"/sendMessage", url.Values{"chat_id": {str(c["chatId"])}, "text": {body}})
		if e != nil {
			return false, "Telegram 发送失败"
		}
		defer resp.Body.Close()
		var reply struct{ OK bool }
		if resp.StatusCode != 200 || json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&reply) != nil || !reply.OK {
			return false, "Telegram 发送失败"
		}
		return true, "OK"
	}
	if channels(c)["emailReady"] != true {
		return false, "SMTP 未配置完整"
	}
	if e := sendMail(c, subject, body); e != nil {
		return false, "邮件发送失败"
	}
	return true, "OK"
}

func sendMail(c object, subject, body string) error {
	host, user, from := str(c["smtpHost"]), str(c["smtpUser"]), str(c["smtpFrom"])
	if from == "" {
		from = user
	}
	sender, e := mail.ParseAddress(from)
	if e != nil {
		return e
	}
	recipient, e := mail.ParseAddress(str(c["smtpTo"]))
	if e != nil {
		return e
	}
	sender.Name = "simJ"
	deadline := time.Now().Add(25 * time.Second)
	addr := net.JoinHostPort(host, strconv.FormatInt(integer(c["smtpPort"], 465), 10))
	conn, e := tls.DialWithDialer(&net.Dialer{Deadline: deadline}, "tcp", addr, &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12})
	if e != nil {
		return e
	}
	defer conn.Close()
	if e = conn.SetDeadline(deadline); e != nil {
		return e
	}
	client, e := smtp.NewClient(conn, host)
	if e != nil {
		return e
	}
	defer client.Close()
	if e = client.Auth(smtp.PlainAuth("", user, str(c["smtpPass"]), host)); e != nil {
		return e
	}
	if e = client.Mail(sender.Address); e != nil {
		return e
	}
	if e = client.Rcpt(recipient.Address); e != nil {
		return e
	}
	w, e := client.Data()
	if e != nil {
		return e
	}
	_, e = fmt.Fprintf(w, "From: %s\r\nTo: %s\r\nSubject: %s\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n", sender.String(), recipient.String(), mime.BEncoding.Encode("UTF-8", subject))
	if e != nil {
		return e
	}
	for line := base64.StdEncoding.EncodeToString([]byte(body)); len(line) > 0; {
		n := min(76, len(line))
		if _, e = io.WriteString(w, line[:n]+"\r\n"); e != nil {
			return e
		}
		line = line[n:]
	}
	if e = w.Close(); e != nil {
		return e
	}
	_ = client.Quit()
	return nil
}
