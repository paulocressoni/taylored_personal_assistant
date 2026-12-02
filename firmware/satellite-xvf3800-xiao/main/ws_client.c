#include "ws_client.h"

#include <stdio.h>
#include <string.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "esp_websocket_client.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "audio_i2s.h"
#include "satellite.h"
#include "wifi.h"

static const char *TAG = "ws";

/* Frames the server sends can exceed one WebSocket frame, in which case the
 * client delivers them in pieces. This buffer reassembles one text payload. */
#define WS_TEXT_MAX 1024

static SemaphoreHandle_t s_lock;
static esp_websocket_client_handle_t s_client;
static char s_text[WS_TEXT_MAX];
static size_t s_text_len;

/* When the current session was established, and whether its ending has been
 * reported yet. A teardown raises more than one event -- an error is followed
 * by a disconnect -- and each would otherwise count as a separate lost
 * session. */
static int64_t s_connected_ms;
static bool s_end_reported;

/* Per-link diagnostics. Reset on every connect; `s_link` is the join key
 * between the periodic status line and the session-end line. The close code
 * matters because the library reports some transport failures as "none" and a
 * 1006 arrives as a close frame with no close frame behind it. */
static uint32_t s_link;
static int s_close_code = -1;
static uint32_t s_tx_audio_frames;
static uint32_t s_tx_text_frames;
static uint32_t s_tx_audio_failed;
static uint32_t s_rx_audio_msgs;
static uint32_t s_rx_text_msgs;
static uint32_t s_tx_max_ms;
static uint32_t s_tx_slow;
/* How the LAST failed audio write failed. A write that times out spends the
 * whole budget; a socket-level poll error comes back sooner. The 2 s capture
 * could not tell the two apart after the fact, which is why this is kept. */
static uint32_t s_tx_fail_ms;
static int s_tx_fail_len;

static const char *error_type_name(esp_websocket_error_type_t type) {
    switch (type) {
        case WEBSOCKET_ERROR_TYPE_NONE:
            return "none";
        case WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT:
            return "tcp transport";
        case WEBSOCKET_ERROR_TYPE_PONG_TIMEOUT:
            return "pong timeout";
        case WEBSOCKET_ERROR_TYPE_HANDSHAKE:
            return "handshake";
        case WEBSOCKET_ERROR_TYPE_SERVER_CLOSE:
            return "server close";
        default:
            return "unknown";
    }
}

/* Log how long the session lived. A regular 1800 s pattern in this number
 * names the culprit faster than any server-side forensics: it separates "the
 * network is flaky" from "something on the path kills a connection every half
 * hour", which are fixed in completely different places. */
static void report_session_end(const char *how) {
    if (s_end_reported) {
        return;
    }
    s_end_reported = true;
    if (s_connected_ms == 0) {
        ESP_LOGW(TAG, "session ended before it was established (%s)", how);
        return;
    }
    /* Both sides in milliseconds: esp_timer_get_time() is microseconds, and
     * mixing the two silently yields the uptime instead of the duration. */
    const long long lived_s = (long long)((esp_timer_get_time() / 1000 - s_connected_ms) / 1000);
    char rssi[12];
    char queue[24];
    char code[12];
    char fail_ms[12];
    wifi_rssi_text(rssi, sizeof(rssi));
    satellite_uplink_text(queue, sizeof(queue));
    if (s_close_code < 0) {
        snprintf(code, sizeof(code), "none");
    } else {
        snprintf(code, sizeof(code), "%d", s_close_code);
    }
    if (s_tx_fail_ms == 0) {
        snprintf(fail_ms, sizeof(fail_ms), "none");
    } else {
        snprintf(fail_ms, sizeof(fail_ms), "%u", (unsigned)s_tx_fail_ms);
    }
    ESP_LOGW(TAG,
             "session ended after %lld s (%s) code=%s link=%u rssi=%s queue=%s "
             "tx_audio=%u tx_text=%u tx_audio_failed=%u rx_audio=%u rx_text=%u "
             "tx_max_ms=%u tx_slow=%u tx_fail_ms=%s tx_fail_len=%d",
             lived_s, how, code, (unsigned)s_link, rssi, queue, (unsigned)s_tx_audio_frames,
             (unsigned)s_tx_text_frames, (unsigned)s_tx_audio_failed, (unsigned)s_rx_audio_msgs,
             (unsigned)s_rx_text_msgs, (unsigned)s_tx_max_ms, (unsigned)s_tx_slow, fail_ms,
             s_tx_fail_len);
}

void ws_session_stats(ws_session_stats_t *out) {
    if (out == NULL) {
        return;
    }
    out->tx_audio_frames = s_tx_audio_frames;
    out->tx_text_frames = s_tx_text_frames;
    out->tx_audio_failed = s_tx_audio_failed;
    out->rx_audio_msgs = s_rx_audio_msgs;
    out->rx_text_msgs = s_rx_text_msgs;
    out->tx_max_ms = s_tx_max_ms;
    out->tx_slow = s_tx_slow;
    out->link = s_link;
}

/* Percent-encode anything that is not unreserved in a URI (RFC 3986), so an
 * API key containing '+', '/' or '=' survives the query string. */
static bool percent_encode(const char *in, char *out, size_t cap) {
    static const char HEX[] = "0123456789ABCDEF";
    size_t j = 0;

    for (size_t i = 0; in[i] != '\0'; i++) {
        const unsigned char c = (unsigned char)in[i];
        const bool unreserved = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
                                (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' ||
                                c == '~';
        if (unreserved) {
            if (j + 1 >= cap) {
                return false;
            }
            out[j++] = (char)c;
        } else {
            if (j + 3 >= cap) {
                return false;
            }
            out[j++] = '%';
            out[j++] = HEX[c >> 4];
            out[j++] = HEX[c & 0x0f];
        }
    }
    out[j] = '\0';
    return true;
}

/* Assemble the full URI. The key travels as a query parameter because the
 * client does not offer a subprotocol header, which is what the browser uses. */
static bool build_uri(char *out, size_t cap) {
    if (CONFIG_SATELLITE_SERVER_URI[0] == '\0' || CONFIG_SATELLITE_API_KEY[0] == '\0') {
        ESP_LOGE(TAG, "server URI or API key is empty: run idf.py menuconfig");
        return false;
    }

    char key[3 * 128 + 1];
    if (!percent_encode(CONFIG_SATELLITE_API_KEY, key, sizeof(key))) {
        ESP_LOGE(TAG, "API key is too long to encode");
        return false;
    }

    const char *separator = strchr(CONFIG_SATELLITE_SERVER_URI, '?') == NULL ? "?" : "&";
    const int written =
        snprintf(out, cap, "%s%sapi_key=%s", CONFIG_SATELLITE_SERVER_URI, separator, key);
    return written > 0 && (size_t)written < cap;
}

/* The first frame of a session: which conversation, and the audio contract. */
static void send_start_frame(esp_websocket_client_handle_t client) {
    char device[64];
    char session[80];
    char frame[256];

    satellite_device_id(device, sizeof(device));
    snprintf(session, sizeof(session), "sat-%s", device);

    const int len = snprintf(frame, sizeof(frame),
                             "{\"session_id\":\"%s\",\"device_id\":\"%s\","
                             "\"output_sample_rate\":%d}",
                             session, device, AUDIO_SAMPLE_RATE);
    if (len <= 0 || (size_t)len >= sizeof(frame)) {
        ESP_LOGE(TAG, "start frame does not fit");
        return;
    }

    if (esp_websocket_client_send_text(client, frame, len, pdMS_TO_TICKS(2000)) < 0) {
        ESP_LOGE(TAG, "could not send the start frame");
        return;
    }
    s_tx_text_frames++;
    ESP_LOGI(TAG, "session %s -> %s", session, device);
}

static void handle_close(uint16_t code) {
    /* Remembered for the session-end line: a 1006 is the "no close frame"
     * case and must not be classified as a clean end just because the event is
     * called CLOSED. */
    s_close_code = (int)code;
    /* 1008 is policy: a wrong key, or voice switched off on the server.
     * Retrying will not fix it, so it is worth saying so plainly. */
    switch (code) {
        case 1000:
            ESP_LOGI(TAG, "server closed normally (1000)");
            break;
        case 1001:
            ESP_LOGW(TAG, "server is going away (1001): shutting down or reloading");
            break;
        case 1003:
            ESP_LOGE(TAG, "server rejected the start frame (1003)");
            break;
        case 1006:
            ESP_LOGW(TAG, "connection lost without a close frame (1006)");
            break;
        case 1008:
            ESP_LOGE(TAG, "server refused the session (1008): check the API key and VOICE_ENABLED");
            break;
        case 1011:
            /* The reference server sends this when its side of the WebSocket
             * keepalive times out, which means it stopped hearing from us --
             * a stalled uplink, not a rejected session. */
            ESP_LOGE(TAG, "server reported an internal error (1011): often a keepalive timeout");
            break;
        case 1013:
            ESP_LOGW(TAG, "server is busy or rate limiting (1013)");
            break;
        default:
            ESP_LOGW(TAG, "server closed the socket (code %u)", code);
            break;
    }
}

static void ws_event_handler(void *arg, esp_event_base_t base, int32_t id, void *event_data) {
    esp_websocket_client_handle_t client = (esp_websocket_client_handle_t)arg;
    const esp_websocket_event_data_t *data = (const esp_websocket_event_data_t *)event_data;

    switch (id) {
        case WEBSOCKET_EVENT_CONNECTED:
            ESP_LOGI(TAG, "connected");
            s_connected_ms = esp_timer_get_time() / 1000;
            s_end_reported = false;
            s_link++;
            s_close_code = -1;
            s_tx_audio_frames = 0;
            s_tx_text_frames = 0;
            s_tx_audio_failed = 0;
            s_rx_audio_msgs = 0;
            s_rx_text_msgs = 0;
            s_tx_max_ms = 0;
            s_tx_slow = 0;
            s_tx_fail_ms = 0;
            s_tx_fail_len = 0;
            satellite_on_ws_connected();
            send_start_frame(client);
            break;

        case WEBSOCKET_EVENT_DATA:
            if (data == NULL) {
                break;
            }
            /* One message can arrive in several DATA events; the first has
             * payload_offset 0, so counting only that makes the device's
             * message count comparable with the server's frame count. */
            if (data->payload_offset == 0) {
                if (data->op_code == 0x02) {
                    s_rx_audio_msgs++;
                } else if (data->op_code == 0x01) {
                    s_rx_text_msgs++;
                }
            }
            /* 0x01 is a text frame; 0x02 is the answer's audio. */
            if (data->op_code == 0x02) {
                satellite_on_ws_binary((const uint8_t *)data->data_ptr, (size_t)data->data_len);
            } else if (data->op_code == 0x01) {
                if (data->payload_offset == 0) {
                    s_text_len = 0;
                }
                const size_t room = sizeof(s_text) - s_text_len - 1;
                const size_t copy = (size_t)data->data_len < room ? (size_t)data->data_len : room;
                memcpy(s_text + s_text_len, data->data_ptr, copy);
                s_text_len += copy;

                if (data->payload_offset + data->data_len >= data->payload_len) {
                    s_text[s_text_len] = '\0';
                    satellite_on_ws_text(s_text, s_text_len);
                    s_text_len = 0;
                }
            }
            break;

        case WEBSOCKET_EVENT_CLOSED:
            /* A CLOSE frame arrives as this event, not as a DATA frame, but the
             * event data still carries the RFC 6455 status code. This client
             * version exposes no reason string, so the code is all there is. */
            if (data != NULL) {
                handle_close((uint16_t)data->close_status_code);
            }
            report_session_end("close frame");
            satellite_on_ws_down();
            break;

        case WEBSOCKET_EVENT_ERROR: {
            /* The error type says which layer gave up, and that decides what to
             * do about it: a transport error is the network path, a handshake
             * error is the URI or the key, a pong timeout is a server that
             * stopped answering. Only the transport and handshake events fill
             * the rest of error_handle -- reading it for any other type prints
             * uninitialised memory, which reads like a real errno and is not. */
            const esp_websocket_error_type_t type =
                data != NULL ? data->error_handle.error_type : WEBSOCKET_ERROR_TYPE_NONE;
            if (type == WEBSOCKET_ERROR_TYPE_SERVER_CLOSE && data != NULL) {
                /* A server-initiated close carries its code here, not in a
                 * CLOSED event; without it 1011/1013 would look like "server
                 * close" with no way to tell policy from a crash. */
                s_close_code = (int)data->close_status_code;
            }
            if (type == WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT) {
                ESP_LOGW(TAG, "error: tcp transport (socket errno %d, esp_err 0x%x)",
                         data->error_handle.esp_transport_sock_errno,
                         (unsigned)data->error_handle.esp_tls_last_esp_err);
            } else if (type == WEBSOCKET_ERROR_TYPE_HANDSHAKE) {
                ESP_LOGE(TAG, "handshake failed (HTTP %d): check the URI and the API key",
                         data->error_handle.esp_ws_handshake_status_code);
            } else {
                ESP_LOGW(TAG, "error: %s", error_type_name(type));
            }
            report_session_end(error_type_name(type));
            satellite_on_ws_down();
            break;
        }

        case WEBSOCKET_EVENT_DISCONNECTED:
            report_session_end("disconnected");
            satellite_on_ws_down();
            break;

        default:
            break;
    }
}

esp_err_t ws_start(void) {
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();
        if (s_lock == NULL) {
            return ESP_ERR_NO_MEM;
        }
    }
    if (xSemaphoreTake(s_lock, pdMS_TO_TICKS(1000)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }

    esp_err_t err = ESP_OK;
    if (s_client != NULL) {
        goto out;
    }

    char uri[512];
    if (!build_uri(uri, sizeof(uri))) {
        err = ESP_ERR_INVALID_ARG;
        goto out;
    }

    /* The URI is logged without the key, which must never appear in a log. */
    ESP_LOGI(TAG, "connecting to %s", CONFIG_SATELLITE_SERVER_URI);

    esp_websocket_client_config_t cfg = {
        .uri = uri,
        /* Large enough for one server frame: the PCM chunks can be a few KB. */
        .buffer_size = 4096,
        .task_stack = 6144,
        /* The supervisor decides when to retry, so the client must not do it
         * behind our back: two reconnect loops would race. */
        .disable_auto_reconnect = true,
        /* Bounds the PING/PONG send path too: in 1.8.0 that path holds both
         * locks while it calls esp_transport_ws_send_raw(..., this value), so
         * a 10 s stall there would block inbound dispatch for 10 s. Two
         * seconds is ample for a LAN connect and handshake. */
        .network_timeout_ms = 2000,
        /* TCP keepalive is belt-and-braces on top of the 10 s WS pings: it
         * probes a silently dead path and keeps middlebox state fresh. Idle is
         * above the ping interval so the probe can actually fire. */
        .keep_alive_enable = true,
        .keep_alive_idle = 20,
        .keep_alive_interval = 5,
        .keep_alive_count = 3,
    };

    s_client = esp_websocket_client_init(&cfg);
    if (s_client == NULL) {
        err = ESP_ERR_NO_MEM;
        goto out;
    }

    err = esp_websocket_register_events(s_client, WEBSOCKET_EVENT_ANY, ws_event_handler, s_client);
    if (err == ESP_OK) {
        err = esp_websocket_client_start(s_client);
    }
    if (err != ESP_OK) {
        esp_websocket_client_destroy(s_client);
        s_client = NULL;
    }

out:
    xSemaphoreGive(s_lock);
    return err;
}

void ws_stop(void) {
    if (s_lock == NULL) {
        return;
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    if (s_client != NULL) {
        esp_websocket_client_stop(s_client);
        esp_websocket_client_destroy(s_client);
        s_client = NULL;
    }
    s_text_len = 0;
    xSemaphoreGive(s_lock);
}

bool ws_is_connected(void) {
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) {
        return false;
    }
    const bool connected = s_client != NULL && esp_websocket_client_is_connected(s_client);
    xSemaphoreGive(s_lock);
    return connected;
}

bool ws_send_audio(const int16_t *samples, size_t count) {
    /* Called from the uplink task, never from the audio task, so waiting here
     * is safe: the capture path has already handed the frame over. The client
     * holds its own lock for the whole of a receive-and-dispatch cycle, so
     * during a burst of answer audio a short timeout would always fail. */
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) {
        return false;
    }

    bool sent = false;
    if (s_client != NULL && esp_websocket_client_is_connected(s_client)) {
        const int bytes = (int)(count * sizeof(int16_t));
        const int64_t started = esp_timer_get_time();
        /* 2 s: the 23 h soak on the 1 s value measured every SURVIVING stall at
         * <= 984 ms, in a plateau series (150/170/225/278/431/517/634/866 ms)
         * that is a TCP retransmission backoff, and every loss was a write that
         * crossed the budget. Holding tx_lock this long is safe: a PING that
         * cannot take it is skipped ("Could not lock ... for PING"), not fatal,
         * and the PONG watchdog (120 s) still ends a genuinely dead link. */
        const int written = esp_websocket_client_send_bin(s_client, (const char *)samples, bytes,
                                                          pdMS_TO_TICKS(2000));
        sent = written == bytes;
        /* Measured even when the send failed: the duration is exactly what the
         * next budget decision needs, and the library aborts the socket on a
         * transport error, so this is the last chance to record it. */
        const uint32_t elapsed_ms = (uint32_t)((esp_timer_get_time() - started) / 1000);
        if (elapsed_ms > s_tx_max_ms) {
            s_tx_max_ms = elapsed_ms;
        }
        if (elapsed_ms > 100) {
            s_tx_slow++;
        }
        if (sent) {
            s_tx_audio_frames++;
        } else {
            s_tx_audio_failed++;
            s_tx_fail_ms = elapsed_ms;
            s_tx_fail_len = written;
            /* The one datum the 2 s capture could not recover: whether this was
             * our timeout (elapsed == the whole budget) or a poll error that
             * came back sooner. Both abort the socket, so log it here. */
            char failed_queue[24];
            satellite_uplink_text(failed_queue, sizeof(failed_queue));
            ESP_LOGE(TAG,
                     "audio send failed after %u ms (returned %d of %d bytes, "
                     "connected=%d, queue=%s)",
                     (unsigned)elapsed_ms, written, bytes,
                     (int)esp_websocket_client_is_connected(s_client), failed_queue);
        }
    }
    xSemaphoreGive(s_lock);
    return sent;
}

bool ws_send_text(const char *text) {
    if (s_lock == NULL || xSemaphoreTake(s_lock, pdMS_TO_TICKS(50)) != pdTRUE) {
        return false;
    }

    bool sent = false;
    if (s_client != NULL && esp_websocket_client_is_connected(s_client)) {
        const int len = (int)strlen(text);
        /* Kept at 1 s: the supervisor sends the keepalive from the same task
         * that watches for reconnects, so a 2 s budget would delay recovery. */
        sent = esp_websocket_client_send_text(s_client, text, len, pdMS_TO_TICKS(1000)) == len;
        if (sent) {
            s_tx_text_frames++;
        }
    }
    xSemaphoreGive(s_lock);
    return sent;
}
