/*
 * fl_control.c — 极简 OBS 控制插件（为视频号直播伴侣内置 OBS 30.1.2 编写）
 *
 * 不依赖 Qt、不依赖 obs-frontend-api，只用 libobs 的 C API。
 * 加载后在本机 127.0.0.1 的 47821~47830 端口开一个纯文本控制通道：
 *
 *   请求（每行一条，\n 结尾）：
 *     PING
 *     LIST
 *     SET<TAB><scene_index><TAB><item_id><TAB><0|1>
 *     TOGGLE<TAB><scene_index><TAB><item_id>
 *
 *   响应：
 *     OK<TAB>1                        （PING）
 *     SCENE<TAB><idx><TAB><name>
 *     ITEM<TAB><idx><TAB><id><TAB><0|1><TAB><name>
 *     END
 *     OK<TAB><new_visible>            （SET/TOGGLE 成功）
 *     ERR<TAB><reason>
 *
 * 构建：vendor\tcc\tcc\tcc.exe -shared -o fl_control.dll fl_control.c
 */

#include <windows.h>
#include <stdio.h>
#include <stdarg.h>
#include <string.h>
#include <stdlib.h>

#define EXPORT __declspec(dllexport)
#define OBS_API_VER 0x1E010002u /* 30.1.2 */
#define PORT_FIRST 47821
#define PORT_LAST 47830
#define OUT_CAP (512 * 1024)
#define LINE_CAP 4096

typedef void *obs_source_t;
typedef void *obs_scene_t;
typedef void *obs_sceneitem_t;

typedef int (*enum_scene_cb_t)(void *param, obs_source_t *source);
typedef int (*enum_item_cb_t)(obs_scene_t *scene, obs_sceneitem_t *item, void *param);

typedef unsigned char (*p_obs_enum_scenes)(enum_scene_cb_t cb, void *param);
typedef obs_scene_t *(*p_obs_scene_from_source)(obs_source_t *source);
typedef const char *(*p_obs_source_get_name)(obs_source_t *source);
typedef unsigned char (*p_obs_scene_enum_items)(obs_scene_t *scene, enum_item_cb_t cb, void *param);
typedef unsigned long long (*p_obs_sceneitem_get_id)(obs_sceneitem_t *item);
typedef obs_source_t *(*p_obs_sceneitem_get_source)(obs_sceneitem_t *item);
typedef unsigned char (*p_obs_sceneitem_visible)(obs_sceneitem_t *item);
typedef void (*p_obs_sceneitem_set_visible)(obs_sceneitem_t *item, unsigned char visible);

static p_obs_enum_scenes api_enum_scenes = NULL;
static p_obs_scene_from_source api_scene_from_source = NULL;
static p_obs_source_get_name api_source_get_name = NULL;
static p_obs_scene_enum_items api_scene_enum_items = NULL;
static p_obs_sceneitem_get_id api_sceneitem_get_id = NULL;
static p_obs_sceneitem_get_source api_sceneitem_get_source = NULL;
static p_obs_sceneitem_visible api_sceneitem_visible = NULL;
static p_obs_sceneitem_set_visible api_sceneitem_set_visible = NULL;

static volatile int g_stop = 0;
static HANDLE g_thread = NULL;
static void *g_module_ptr = NULL;

/* ------------------------------------------------------------------ 日志 */
static void logmsg(const char *fmt, ...)
{
    char tmp[MAX_PATH];
    char path[MAX_PATH + 64];
    DWORD n;
    FILE *f;
    va_list ap;

    n = GetTempPathA(sizeof(tmp), tmp);
    if (n == 0 || n >= sizeof(tmp))
        return;
    strcpy(path, tmp);
    strcat(path, "kjj_fl_plugin.log");

    f = fopen(path, "a");
    if (!f)
        return;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

/* -------------------------------------------------------------- 小工具 */
static void u64_to_dec(unsigned long long v, char *buf)
{
    char tmp[32];
    int i = 0, j = 0;
    if (v == 0) {
        buf[0] = '0';
        buf[1] = 0;
        return;
    }
    while (v > 0 && i < (int)sizeof(tmp)) {
        tmp[i++] = (char)('0' + (int)(v % 10));
        v /= 10;
    }
    while (i > 0)
        buf[j++] = tmp[--i];
    buf[j] = 0;
}

static unsigned long long parse_u64(const char *s)
{
    unsigned long long v = 0;
    while (*s >= '0' && *s <= '9') {
        v = v * 10 + (unsigned long long)(*s - '0');
        s++;
    }
    return v;
}

static void out_reset(void);
static void out_str(const char *s);
static void out_printf(const char *fmt, ...);
static void out_name(const char *name);

/* ------------------------------------------------------------ 列表缓冲 */
static char g_out[OUT_CAP];
static int g_out_len = 0;

static void out_reset(void)
{
    g_out_len = 0;
    g_out[0] = 0;
}

static void out_str(const char *s)
{
    int n;
    if (!s)
        return;
    n = (int)strlen(s);
    if (g_out_len + n >= OUT_CAP - 1)
        n = OUT_CAP - 1 - g_out_len;
    if (n <= 0)
        return;
    memcpy(g_out + g_out_len, s, (size_t)n);
    g_out_len += n;
    g_out[g_out_len] = 0;
}

static void out_printf(const char *fmt, ...)
{
    char tmp[2048];
    va_list ap;
    int n;
    va_start(ap, fmt);
    n = vsnprintf(tmp, sizeof(tmp), fmt, ap);
    va_end(ap);
    if (n < 0)
        return;
    if (n >= (int)sizeof(tmp))
        tmp[sizeof(tmp) - 1] = 0;
    out_str(tmp);
}

static void out_name(const char *name)
{
    char b[2];
    if (!name)
        return;
    b[1] = 0;
    while (*name) {
        char c = *name++;
        if (c == '\t' || c == '\r' || c == '\n')
            c = ' ';
        b[0] = c;
        out_str(b);
    }
}

/* ------------------------------------------------------------ OBS 遍历 */
typedef struct {
    int mode; /* 0=list 1=set 2=toggle */
    int target_scene;
    unsigned long long target_id;
    int set_visible;
    int scene_index;
    int done;
    int found;
    int new_visible;
} Ctx;

typedef struct {
    Ctx *c;
    int scene_idx;
    obs_scene_t *scene;
} ItemCtx;

static int item_cb(obs_scene_t *scene, obs_sceneitem_t *item, void *param)
{
    ItemCtx *ic = (ItemCtx *)param;
    Ctx *c = ic->c;
    unsigned long long id;
    obs_source_t *src;
    const char *name;
    int vis;

    if (!item || !c)
        return 1;

    id = api_sceneitem_get_id ? api_sceneitem_get_id(item) : 0;
    src = api_sceneitem_get_source ? api_sceneitem_get_source(item) : NULL;
    name = (src && api_source_get_name) ? api_source_get_name(src) : "";
    vis = (api_sceneitem_visible && api_sceneitem_visible(item)) ? 1 : 0;

    if (c->mode == 0) {
        char idbuf[32];
        u64_to_dec(id, idbuf);
        out_printf("ITEM\t%d\t%s\t%d\t", ic->scene_idx, idbuf, vis);
        out_name(name);
        out_str("\n");
        return 1;
    }

    if (ic->scene_idx == c->target_scene && id == c->target_id) {
        if (c->mode == 2)
            c->set_visible = vis ? 0 : 1;
        if (api_sceneitem_set_visible)
            api_sceneitem_set_visible(item, (unsigned char)(c->set_visible ? 1 : 0));
        c->new_visible = c->set_visible;
        c->found = 1;
        c->done = 1;
        return 0;
    }
    return 1;
}

static int scene_cb(void *param, obs_source_t *source)
{
    Ctx *c = (Ctx *)param;
    int idx;
    obs_scene_t *scene;
    ItemCtx ic;

    if (!c)
        return 0;
    idx = c->scene_index++;

    if (c->mode != 0 && idx != c->target_scene)
        return 1;

    scene = api_scene_from_source ? api_scene_from_source(source) : NULL;
    if (!scene)
        return 1;

    if (c->mode == 0) {
        const char *sname = api_source_get_name ? api_source_get_name(source) : "";
        out_printf("SCENE\t%d\t", idx);
        out_name(sname);
        out_str("\n");
    }

    ic.c = c;
    ic.scene_idx = idx;
    ic.scene = scene;
    if (api_scene_enum_items)
        api_scene_enum_items(scene, item_cb, &ic);

    if (c->done)
        return 0;
    return 1;
}

/* ------------------------------------------------------------ 套接字 */
typedef unsigned long long SOCKET_T;
typedef int (*fn_WSAStartup)(unsigned short, void *);
typedef int (*fn_WSACleanup)(void);
typedef SOCKET_T (*fn_socket)(int, int, int);
typedef int (*fn_bind)(SOCKET_T, const void *, int);
typedef int (*fn_listen)(SOCKET_T, int);
typedef SOCKET_T (*fn_accept)(SOCKET_T, void *, int *);
typedef int (*fn_recv)(SOCKET_T, char *, int, int);
typedef int (*fn_send)(SOCKET_T, const char *, int, int);
typedef int (*fn_closesocket)(SOCKET_T);
typedef int (*fn_select)(int, void *, void *, void *, void *);
typedef unsigned short (*fn_htons)(unsigned short);
typedef unsigned long (*fn_inet_addr)(const char *);

typedef struct {
    unsigned int fd_count;
    SOCKET_T fd_array[64];
} fd_set_t;

typedef struct {
    long tv_sec;
    long tv_usec;
} timeval_t;

typedef struct {
    unsigned short sin_family;
    unsigned short sin_port;
    unsigned long sin_addr;
    char sin_zero[8];
} sockaddr_in_t;

static fn_WSAStartup p_WSAStartup = NULL;
static fn_WSACleanup p_WSACleanup = NULL;
static fn_socket p_socket = NULL;
static fn_bind p_bind = NULL;
static fn_listen p_listen = NULL;
static fn_accept p_accept = NULL;
static fn_recv p_recv = NULL;
static fn_send p_send = NULL;
static fn_closesocket p_closesocket = NULL;
static fn_select p_select = NULL;
static fn_htons p_htons = NULL;
static fn_inet_addr p_inet_addr = NULL;

#define AF_INET_ 2
#define SOCK_STREAM_ 1
#define IPPROTO_TCP_ 6
#define SO_REUSEADDR_ 0x0004
#define SOL_SOCKET_ 0xFFFF
#define INVALID_SOCKET_T (~0ULL)

static SOCKET_T g_client = INVALID_SOCKET_T;

static int resolve_ws2(void)
{
    HMODULE h = GetModuleHandleA("ws2_32.dll");
    if (!h)
        h = LoadLibraryA("ws2_32.dll");
    if (!h) {
        logmsg("ws2_32.dll load failed");
        return 0;
    }
#define GETWS(name) do { p_##name = (fn_##name)GetProcAddress(h, #name); \
    if (!p_##name) { logmsg("missing ws2 func %s", #name); return 0; } } while (0)
    GETWS(WSAStartup);
    GETWS(WSACleanup);
    GETWS(socket);
    GETWS(bind);
    GETWS(listen);
    GETWS(accept);
    GETWS(recv);
    GETWS(send);
    GETWS(closesocket);
    GETWS(select);
    GETWS(htons);
    GETWS(inet_addr);
#undef GETWS
    return 1;
}

static int send_all(const char *buf, int len)
{
    int sent = 0;
    if (g_client == INVALID_SOCKET_T)
        return -1;
    while (sent < len) {
        int n = p_send(g_client, buf + sent, len - sent, 0);
        if (n <= 0)
            return -1;
        sent += n;
    }
    return 0;
}

static int send_str(const char *s)
{
    return send_all(s, (int)strlen(s));
}

static void handle_line(char *line)
{
    Ctx c;

    if (strcmp(line, "PING") == 0) {
        send_str("OK\t1\n");
        return;
    }
    if (strcmp(line, "LIST") == 0) {
        if (!api_enum_scenes) {
            send_str("ERR\tno_api\n");
            return;
        }
        out_reset();
        memset(&c, 0, sizeof(c));
        c.mode = 0;
        api_enum_scenes(scene_cb, &c);
        out_str("END\n");
        send_all(g_out, g_out_len);
        return;
    }
    if (strncmp(line, "SET\t", 4) == 0 || strncmp(line, "TOGGLE\t", 7) == 0) {
        char *p = strchr(line, '\t');
        char *q;
        char *r;
        if (!p) {
            send_str("ERR\tbad\n");
            return;
        }
        *p++ = 0;
        q = strchr(p, '\t');
        if (!q) {
            send_str("ERR\tbad\n");
            return;
        }
        *q++ = 0;
        memset(&c, 0, sizeof(c));
        c.mode = (strcmp(line, "SET") == 0) ? 1 : 2;
        c.target_scene = atoi(p);
        if (c.mode == 1) {
            r = strchr(q, '\t');
            if (r) {
                *r++ = 0;
            }
            c.set_visible = (r && r[0] == '1') ? 1 : 0;
        }
        c.target_id = parse_u64(q);
        if (!api_enum_scenes || !api_sceneitem_set_visible) {
            send_str("ERR\tno_api\n");
            return;
        }
        api_enum_scenes(scene_cb, &c);
        if (c.found) {
            char buf[64];
            char num[8];
            u64_to_dec((unsigned long long)(c.new_visible ? 1 : 0), num);
            strcpy(buf, "OK\t");
            strcat(buf, num);
            strcat(buf, "\n");
            send_str(buf);
        } else {
            send_str("ERR\tnot_found\n");
        }
        return;
    }
    send_str("ERR\tunknown\n");
}

static void serve_client(SOCKET_T c)
{
    char buf[LINE_CAP];
    int used = 0;

    logmsg("client connected");
    g_client = c;
    while (!g_stop) {
        fd_set_t rf;
        timeval_t tv;
        int r;
        int n;
        int i, start;

        memset(&rf, 0, sizeof(rf));
        rf.fd_count = 1;
        rf.fd_array[0] = c;
        tv.tv_sec = 0;
        tv.tv_usec = 200000;
        r = p_select(0, &rf, NULL, NULL, &tv);
        if (r < 0)
            break;
        if (r == 0)
            continue;

        n = p_recv(c, buf + used, LINE_CAP - 1 - used, 0);
        if (n <= 0)
            break;
        used += n;
        buf[used] = 0;

        start = 0;
        for (i = 0; i < used; i++) {
            if (buf[i] == '\n') {
                buf[i] = 0;
                if (i > start && buf[i - 1] == '\r')
                    buf[i - 1] = 0;
                handle_line(buf + start);
                start = i + 1;
            }
        }
        if (start > 0) {
            memmove(buf, buf + start, (size_t)(used - start));
            used -= start;
        }
        if (used >= LINE_CAP - 2) {
            used = 0;
            send_str("ERR\tline_too_long\n");
        }
    }
    p_closesocket(c);
    g_client = INVALID_SOCKET_T;
    logmsg("client disconnected");
}

static DWORD WINAPI server_thread(LPVOID param)
{
    char wsa[512];
    SOCKET_T listen_sock = INVALID_SOCKET_T;
    int port;
    fd_set_t rf;
    timeval_t tv;
    int r;
    SOCKET_T c;

    (void)param;
    logmsg("server_thread start");

    if (!resolve_ws2())
        return 0;
    if (p_WSAStartup(0x0202, wsa) != 0) {
        logmsg("WSAStartup failed");
        return 0;
    }

    for (port = PORT_FIRST; port <= PORT_LAST; port++) {
        sockaddr_in_t addr;
        int one = 1;
        listen_sock = p_socket(AF_INET_, SOCK_STREAM_, IPPROTO_TCP_);
        if (listen_sock == INVALID_SOCKET_T)
            continue;
        /* 允许重复绑定（不使用 setsockopt，避免额外函数） */
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET_;
        addr.sin_port = p_htons((unsigned short)port);
        addr.sin_addr = p_inet_addr("127.0.0.1");
        if (p_bind(listen_sock, &addr, sizeof(addr)) == 0 && p_listen(listen_sock, 4) == 0) {
            logmsg("listening on 127.0.0.1:%d", port);
            break;
        }
        p_closesocket(listen_sock);
        listen_sock = INVALID_SOCKET_T;
    }

    if (listen_sock == INVALID_SOCKET_T) {
        logmsg("no free port %d-%d", PORT_FIRST, PORT_LAST);
        p_WSACleanup();
        return 0;
    }

    while (!g_stop) {
        memset(&rf, 0, sizeof(rf));
        rf.fd_count = 1;
        rf.fd_array[0] = listen_sock;
        tv.tv_sec = 0;
        tv.tv_usec = 200000;
        r = p_select(0, &rf, NULL, NULL, &tv);
        if (r < 0)
            break;
        if (r == 0)
            continue;
        c = p_accept(listen_sock, NULL, NULL);
        if (c != INVALID_SOCKET_T)
            serve_client(c);
    }

    p_closesocket(listen_sock);
    p_WSACleanup();
    logmsg("server_thread end");
    return 0;
}

/* ------------------------------------------------------------ API 解析 */
static int resolve_obs(void)
{
    HMODULE h = GetModuleHandleA("obs.dll");
    if (!h) {
        logmsg("obs.dll not loaded?");
        return 0;
    }
#define GETOBS(name) do { api_##name = (p_obs_##name)GetProcAddress(h, "obs_" #name); \
    if (!api_##name) logmsg("missing obs api obs_%s", #name); } while (0)
    GETOBS(enum_scenes);
    GETOBS(scene_from_source);
    GETOBS(source_get_name);
    GETOBS(scene_enum_items);
    GETOBS(sceneitem_get_id);
    GETOBS(sceneitem_get_source);
    GETOBS(sceneitem_visible);
    GETOBS(sceneitem_set_visible);
#undef GETOBS

    return api_enum_scenes && api_scene_from_source && api_source_get_name &&
           api_scene_enum_items && api_sceneitem_get_id && api_sceneitem_get_source &&
           api_sceneitem_visible && api_sceneitem_set_visible;
}

/* ------------------------------------------------------- 模块导出接口 */
EXPORT int obs_module_load(void)
{
    logmsg("==== obs_module_load (api_ver=0x%X) ====", (unsigned)OBS_API_VER);
    resolve_obs();
    g_stop = 0;
    g_client = INVALID_SOCKET_T;
    g_thread = CreateThread(NULL, 0, server_thread, NULL, 0, NULL);
    if (!g_thread)
        logmsg("CreateThread failed %lu", (unsigned long)GetLastError());
    return 1;
}

EXPORT void obs_module_unload(void)
{
    logmsg("obs_module_unload");
    g_stop = 1;
    if (g_thread) {
        WaitForSingleObject(g_thread, 5000);
        CloseHandle(g_thread);
        g_thread = NULL;
    }
}

EXPORT void obs_module_set_pointer(void *module)
{
    g_module_ptr = module;
}

EXPORT unsigned int obs_module_ver(void)
{
    return OBS_API_VER;
}

EXPORT void obs_module_set_locale(const char *locale)
{
    (void)locale;
}

EXPORT void obs_module_free_locale(void)
{
}

EXPORT const char *obs_module_get_string(const char *lookup)
{
    return lookup ? lookup : "";
}

EXPORT const char *obs_module_description(void)
{
    return "KJJ FinderLive source toggle control";
}

/* 防止 TCC 在没有 DllMain 时告警；OBS 不需要导出 DllMain。 */
