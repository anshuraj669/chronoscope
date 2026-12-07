/*
 * A small quadcopter flight controller for QNX 8.0, written by hand and
 * instrumented with Chronoscope. Its timing budget is flight.yaml.
 *
 *   attitude_ctrl  5 ms   read an IMU burst over SPI, complementary filter,
 *                         3 PID loops, motor mixer
 *   position_ctrl  20 ms  6-state Kalman filter; publishes the attitude setpoint
 *   telemetry      50 ms  pack a frame, CRC32 it, write it to the flash log over SPI
 *   spi_bus        server one thread owning the SPI bus (MsgReceive/MsgReply)
 *
 * Build and verify against the analysis:
 *   chronoscope run flight.yaml --source flight.c --host <target> --keep-warm
 *
 * The only Chronoscope-specific lines are the chrono_* calls.
 */
#define CHRONO_IMPLEMENTATION
#include "chrono_flight.h"

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <sys/iomsg.h>

/* Workload sizes: how much data each job processes. */
#ifndef IMU_BURST
#define IMU_BURST 640          /* IMU samples read per attitude cycle */
#endif
#ifndef KF_STEPS
#define KF_STEPS 6000          /* Kalman sub-steps per position cycle */
#endif
#ifndef FRAME_BYTES
#define FRAME_BYTES (224 * 1024) /* telemetry frame */
#endif

/* ------------------------------------------------------------------ SPI bus */

enum { OP_IMU_READ = 1, OP_LOG_WRITE = 2 };

typedef struct {
    uint16_t type;             /* _IO_MAX + 1: private message */
    uint16_t op;
    uint32_t len;
    const uint8_t *data;       /* same process: the driver reads it directly */
} spi_msg_t;

typedef struct { float ax, ay, az, gx, gy, gz; uint8_t crc; } imu_sample_t;

static imu_sample_t imu_fifo[IMU_BURST];
static uint8_t flash_log[1 << 20];
static size_t flash_head;
static int spi_chid = -1;
static pthread_mutex_t ready_mx = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t ready_cv = PTHREAD_COND_INITIALIZER;

static uint8_t crc8(const uint8_t *p, size_t n) {
    uint8_t c = 0;
    while (n--) {
        c ^= *p++;
        for (int b = 0; b < 8; b++) c = (uint8_t)(c & 0x80 ? (c << 1) ^ 0x07 : c << 1);
    }
    return c;
}

static uint32_t crc32(const uint8_t *p, size_t n) {
    uint32_t c = 0xffffffffu;
    while (n--) {
        c ^= *p++;
        for (int b = 0; b < 8; b++) c = (c >> 1) ^ (0xedb88320u & -(c & 1u));
    }
    return ~c;
}

/* "Transfer" an IMU burst: synthesise samples (a real driver would clock
 * them in) and check each one's CRC, as the sensor's FIFO protocol requires. */
static void spi_imu_read(void) {
    static uint32_t tick;
    for (int i = 0; i < IMU_BURST; i++, tick++) {
        float t = (float)tick * 1e-3f;
        imu_sample_t *s = &imu_fifo[i];
        s->ax = 0.02f * sinf(3.1f * t); s->ay = 0.03f * cosf(2.3f * t); s->az = 9.81f;
        s->gx = 0.10f * sinf(1.7f * t); s->gy = 0.08f * cosf(1.1f * t); s->gz = 0.01f;
        s->crc = crc8((const uint8_t *)s, offsetof(imu_sample_t, crc));
        if (crc8((const uint8_t *)s, offsetof(imu_sample_t, crc)) != s->crc) s->az = 0;
    }
}

static void spi_log_write(const uint8_t *data, uint32_t len) {
    uint32_t crc = crc32(data, len);                 /* flash page checksum */
    for (uint32_t i = 0; i < len; i += 4096) {       /* page by page into the log */
        uint32_t n = len - i < 4096 ? len - i : 4096;
        if (flash_head + n + 4 > sizeof flash_log) flash_head = 0;
        memcpy(flash_log + flash_head, data + i, n);
        flash_head += n;
    }
    memcpy(flash_log + flash_head, &crc, 4);
}

static void *spi_bus_main(void *arg) {
    (void)arg;
    int chid = chrono_server_start(CHRONO_SERVER_spi_bus);
    pthread_mutex_lock(&ready_mx);
    spi_chid = chid;
    pthread_cond_broadcast(&ready_cv);
    pthread_mutex_unlock(&ready_mx);
    for (;;) {
        spi_msg_t m;
        struct _msg_info info;
        rcvid_t rcvid = MsgReceive(chid, &m, sizeof m, &info);
        if (rcvid <= 0) continue;
        int client = chrono_client_of(&info);
        chrono_serve_begin(CHRONO_SERVER_spi_bus, client);
        if (m.op == OP_IMU_READ) spi_imu_read();
        else if (m.op == OP_LOG_WRITE) spi_log_write(m.data, m.len);
        chrono_serve_end(CHRONO_SERVER_spi_bus, client);
        MsgReply(rcvid, EOK, NULL, 0);
    }
    return NULL;
}

static int spi_connect(void) {
    pthread_mutex_lock(&ready_mx);
    while (spi_chid == -1) pthread_cond_wait(&ready_cv, &ready_mx);
    pthread_mutex_unlock(&ready_mx);
    return ConnectAttach(0, 0, spi_chid, _NTO_SIDE_CHANNEL, 0);
}

static void spi_call(chrono_task_t *t, int coid, uint16_t op, const uint8_t *data, uint32_t len) {
    spi_msg_t m = { .type = _IO_MAX + 1, .op = op, .len = len, .data = data };
    chrono_call_begin(t, CHRONO_SERVER_spi_bus);
    if (MsgSend(coid, &m, sizeof m, NULL, 0) == -1) perror("MsgSend(spi_bus)");
    chrono_call_end(t, CHRONO_SERVER_spi_bus);
}

/* --------------------------------------------------- shared state (seqlock) */

typedef struct { float roll, pitch, yaw, thrust; } setpoint_t;
static setpoint_t setpoint_buf;
static atomic_uint setpoint_seq;

static void setpoint_publish(const setpoint_t *s) {
    atomic_fetch_add(&setpoint_seq, 1);
    setpoint_buf = *s;
    atomic_fetch_add(&setpoint_seq, 1);
}

static setpoint_t setpoint_read(void) {
    setpoint_t s;
    unsigned a, b;
    do {
        a = atomic_load(&setpoint_seq);
        s = setpoint_buf;
        b = atomic_load(&setpoint_seq);
    } while (a != b || (a & 1u));
    return s;
}

static struct { float roll, pitch, yaw; } attitude_state;

/* ------------------------------------------------------------ attitude_ctrl */

typedef struct { float kp, ki, kd, i, prev; } pid_t_;

static float pid_step(pid_t_ *p, float err, float dt) {
    p->i += err * dt;
    float d = (err - p->prev) / dt;
    p->prev = err;
    return p->kp * err + p->ki * p->i + p->kd * d;
}

static void *attitude_main(void *arg) {
    (void)arg;
    chrono_task_t t;
    if (chrono_task_start(&t, CHRONO_TASK_attitude_ctrl) != 0) return NULL;
    int coid = spi_connect();
    pid_t_ pid[3] = { { 4.5f, 0.6f, 0.05f, 0, 0 }, { 4.5f, 0.6f, 0.05f, 0, 0 }, { 2.0f, 0.2f, 0, 0, 0 } };
    float roll = 0, pitch = 0, yaw = 0, motor[4];
    const float dt = 1e-3f, alpha = 0.98f;
    while (chrono_next_job(&t) >= 0) {
        spi_call(&t, coid, OP_IMU_READ, NULL, 0);             /* IMU burst */
        setpoint_t sp = setpoint_read();
        for (int i = 0; i < IMU_BURST; i++) {                  /* complementary filter */
            const imu_sample_t *s = &imu_fifo[i];
            float acc_roll = atan2f(s->ay, s->az), acc_pitch = atan2f(-s->ax, sqrtf(s->ay * s->ay + s->az * s->az));
            roll = alpha * (roll + s->gx * dt) + (1 - alpha) * acc_roll;
            pitch = alpha * (pitch + s->gy * dt) + (1 - alpha) * acc_pitch;
            yaw += s->gz * dt;
        }
        float u[3] = { pid_step(&pid[0], sp.roll - roll, 5e-3f), pid_step(&pid[1], sp.pitch - pitch, 5e-3f),
                       pid_step(&pid[2], sp.yaw - yaw, 5e-3f) };
        motor[0] = sp.thrust + u[0] - u[1] + u[2];             /* X-frame mixer */
        motor[1] = sp.thrust - u[0] - u[1] - u[2];
        motor[2] = sp.thrust - u[0] + u[1] + u[2];
        motor[3] = sp.thrust + u[0] + u[1] - u[2];
        for (int m = 0; m < 4; m++) motor[m] = fminf(fmaxf(motor[m], 0.f), 1.f);
        attitude_state.roll = roll; attitude_state.pitch = pitch; attitude_state.yaw = yaw;
        chrono_job_end(&t);
    }
    return NULL;
}

/* ------------------------------------------------------------ position_ctrl */

#define N 6                     /* x y z vx vy vz */

static void matmul(float a[N][N], float b[N][N], float c[N][N]) {
    for (int i = 0; i < N; i++)
        for (int j = 0; j < N; j++) {
            float s = 0;
            for (int k = 0; k < N; k++) s += a[i][k] * b[k][j];
            c[i][j] = s;
        }
}

static void *position_main(void *arg) {
    (void)arg;
    chrono_task_t t;
    if (chrono_task_start(&t, CHRONO_TASK_position_ctrl) != 0) return NULL;
    float x[N] = { 0 }, P[N][N] = { { 0 } }, F[N][N] = { { 0 } }, Ft[N][N], tmp[N][N], Q = 1e-4f, R = 1e-2f;
    const float h = 20e-3f / KF_STEPS;
    for (int i = 0; i < N; i++) { F[i][i] = 1; P[i][i] = 1; }
    for (int i = 0; i < 3; i++) F[i][i + 3] = h;
    for (int i = 0; i < N; i++) for (int j = 0; j < N; j++) Ft[i][j] = F[j][i];
    float target[3] = { 1.0f, -0.5f, 2.0f };
    while (chrono_next_job(&t) >= 0) {
        for (int s = 0; s < KF_STEPS; s++) {
            float xn[N];                                       /* predict */
            for (int i = 0; i < N; i++) { xn[i] = 0; for (int j = 0; j < N; j++) xn[i] += F[i][j] * x[j]; }
            memcpy(x, xn, sizeof x);
            matmul(F, P, tmp); matmul(tmp, Ft, P);
            for (int i = 0; i < N; i++) P[i][i] += Q;
            for (int i = 0; i < 3; i++) {                      /* update with a position fix */
                float z = target[i] * (1 - expf(-(float)s * h)), k = P[i][i] / (P[i][i] + R);
                x[i] += k * (z - x[i]);
                for (int j = 0; j < N; j++) P[i][j] *= (1 - k);
            }
        }
        setpoint_t sp = { .roll = 0.1f * (target[1] - x[1]) - 0.05f * x[4],
                          .pitch = -0.1f * (target[0] - x[0]) + 0.05f * x[3],
                          .yaw = 0, .thrust = 0.55f + 0.05f * (target[2] - x[2]) };
        setpoint_publish(&sp);
        chrono_job_end(&t);
    }
    return NULL;
}

/* ---------------------------------------------------------------- telemetry */

static uint8_t frame[FRAME_BYTES];

static void *telemetry_main(void *arg) {
    (void)arg;
    chrono_task_t t;
    if (chrono_task_start(&t, CHRONO_TASK_telemetry) != 0) return NULL;
    int coid = spi_connect();
    uint32_t seq = 0;
    while (chrono_next_job(&t) >= 0) {
        for (size_t i = 0; i + 16 <= sizeof frame; i += 16) {  /* pack state snapshots */
            float rec[4] = { attitude_state.roll, attitude_state.pitch, attitude_state.yaw, (float)seq };
            memcpy(frame + i, rec, sizeof rec);
        }
        uint32_t crc = crc32(frame, sizeof frame - 4);
        memcpy(frame + sizeof frame - 4, &crc, 4);
        spi_call(&t, coid, OP_LOG_WRITE, frame, sizeof frame / 4);   /* log a quarter-frame block */
        seq++;
        chrono_job_end(&t);
    }
    return NULL;
}

/* --------------------------------------------------------------------- main */

int main(int argc, char **argv) {
    chrono_init(&argc, argv);
    pthread_t srv, th[3];
    pthread_attr_t a;
    pthread_attr_init(&a);
    pthread_attr_setdetachstate(&a, PTHREAD_CREATE_DETACHED);
    pthread_create(&srv, &a, spi_bus_main, NULL);
    pthread_create(&th[0], NULL, attitude_main, NULL);
    pthread_create(&th[1], NULL, position_main, NULL);
    pthread_create(&th[2], NULL, telemetry_main, NULL);
    for (int i = 0; i < 3; i++) pthread_join(th[i], NULL);
    printf("flight: done, %zu bytes logged\n", flash_head);
    return 0;
}
