// Built-in host achievements engine (achievements.h): works for any Switch game on iOS and macOS.
// Loads per-game catalogs from:
//   1. <dm_dir>/achievements.tsv           (bundled in the app from dm/games/<title_id>/achievements.tsv)
//   2. <DM_ACHIEVEMENTS_DIR>/<title_id>.tsv (user-supplied custom set in Documents/achievements/)
//   3. <DM_ACHIEVEMENTS_DIR>/achievements.tsv (convenience single-game path)
// Unlock state is persisted atomically as <DM_ACHIEVEMENTS_DIR>/<title_id>.json.
//
// Supported triggers (column 6 in achievements.tsv; empty defaults to "hook"):
//   hook[:<match_id>]  — unlocked when observation gate OBS_ACHIEVEMENT fires with matching ID
//   mem:<cond>[ && <cond>...] — RetroAchievements-style per-frame guest memory check:
//       [delta:]<type>:<base>+<off>[->+<off2>...]<op><val>
//       type: u8 u16 u32 u64 i32 i64 f32 f64
//       base: main heap alias aslr abs
//       op:   == != >= <= > < &
//   save:<cond>[ && <cond>...] — checked on every nn::fs::Commit and initial mount:
//       exists:<relpath>
//       contains:<relpath>:<substring>
//       <type>:<relpath>@<offset><op><val>
#include "dm.h"
#include "achievements.h"
#include <mach/mach.h>
#include <dispatch/dispatch.h>
#include <pthread.h>
#include <stdatomic.h>
#include <sys/stat.h>
#include <ctype.h>
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define ACH_MAX        256
#define ACH_CONDS_MAX  8
#define ACH_DEREF_MAX  8

enum { TRIG_HOOK = 0, TRIG_MEM = 1, TRIG_SAVE = 2 };
enum { VAL_U8, VAL_U16, VAL_U32, VAL_U64, VAL_I32, VAL_I64, VAL_F32, VAL_F64 };
enum { OP_EQ, OP_NE, OP_GE, OP_LE, OP_GT, OP_LT, OP_BIT };
enum { BASE_MAIN, BASE_HEAP, BASE_ALIAS, BASE_ASLR, BASE_ABS };
enum { SAVE_EXISTS, SAVE_CONTAINS, SAVE_OFFSET };

typedef struct {
    int delta;
    int vtype;
    int base;
    uint64_t off;
    int nderef;
    int64_t deref[ACH_DEREF_MAX];
    int op;
    int64_t ival;
    uint64_t uval;
    double fval;
    int prev_valid;
    int prev_match;
} mem_cond_t;

typedef struct {
    int kind;               // SAVE_EXISTS, SAVE_CONTAINS, SAVE_OFFSET
    char relpath[128];
    char substr[128];
    int vtype;
    uint64_t off;
    int op;
    int64_t ival;
    uint64_t uval;
    double fval;
} save_cond_t;

typedef struct {
    dm_ach_info_t info;
    int trig_kind;
    char hook_id[64];
    int nmem;
    mem_cond_t mem[ACH_CONDS_MAX];
    int nsave;
    save_cond_t save[ACH_CONDS_MAX];
} ach_entry_t;

static pthread_mutex_t g_ach_lock = PTHREAD_MUTEX_INITIALIZER;
static ach_entry_t g_ach[ACH_MAX];
static int g_nach;
static int g_has_mem;
static int g_has_save;
static int g_ach_enabled = 1;
static int g_ach_inited;
static char g_state_path[1024];
static char g_ach_dir[1024];
static char g_icons_dir[1024];
static char g_user_icons_dir[1024];
static char g_title_id[32];
static module_t *g_main_mod;
static dispatch_queue_t g_io_q;

// From hle_svc.c (same helpers used by hle_cheats.c)
extern void svc_guest_range(uint8_t **base, size_t *size);
extern void svc_alias_range(uint8_t **base, size_t *size);
extern int dm_guest_as_contains(uintptr_t a);

__attribute__((weak)) void front_achievement_unlocked(const char *id, const char *title, const char *desc, float global_pct) {
    LOG("achievement unlocked: [%s] %s (%.1f%%) — %s", id ? id : "", title ? title : "", global_pct, desc ? desc : "");
}

// ---------- helpers ----------

static void trim_ws(char *s) {
    size_t n = strlen(s);
    while (n && (s[n - 1] == '\r' || s[n - 1] == '\n' || s[n - 1] == ' ' || s[n - 1] == '\t')) s[--n] = 0;
    char *p = s;
    while (*p == ' ' || *p == '\t') p++;
    if (p != s) memmove(s, p, strlen(p) + 1);
}

static void mkdir_p(const char *path) {
    char tmp[1024];
    strlcpy(tmp, path, sizeof tmp);
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') { *p = 0; mkdir(tmp, 0755); *p = '/'; }
    }
    mkdir(tmp, 0755);
}

static int guest_read_bytes(uint64_t addr, void *out, size_t len) {
    if (addr < 0x1000 || len == 0) return 0;
    if (!dm_guest_heap_read(addr, out, len)) return 1;
    vm_size_t got = 0;
    return vm_read_overwrite(mach_task_self(), (vm_address_t)addr, (vm_size_t)len, (vm_address_t)out, &got) == KERN_SUCCESS && got == len;
}

static int guest_read_cstr(uint64_t addr, char *out, size_t cap) {
    if (addr < 0x1000 || cap < 2) return 0;
    size_t want = cap - 1;
    // Read in small chunks so a string near a page boundary never fails across an unmapped next page
    size_t pos = 0;
    while (pos < want) {
        size_t page_left = 0x1000 - ((addr + pos) & 0xfff);
        size_t chunk = want - pos;
        if (chunk > page_left) chunk = page_left;
        if (chunk > 64) chunk = 64;
        if (!guest_read_bytes(addr + pos, out + pos, chunk)) {
            if (pos == 0) return 0;
            break;
        }
        for (size_t i = 0; i < chunk; i++) {
            if (out[pos + i] == 0) return 1;
        }
        pos += chunk;
    }
    out[pos] = 0;
    return pos > 0;
}

// Read a Unity IL2CPP System.String (Il2CppString: int32_t length @ +0x10, uint16_t chars[] @ +0x14)
// as UTF-8 into `out`.
static int guest_read_il2cpp_str(uint64_t addr, char *out, size_t cap) {
    if (addr < 0x1000 || cap < 2) return 0;
    int32_t slen = 0;
    if (!guest_read_bytes(addr + 0x10, &slen, 4)) return 0;
    if (slen <= 0 || slen > 256) return 0;
    uint16_t u16[256];
    size_t n = (size_t)slen;
    if (!guest_read_bytes(addr + 0x14, u16, n * 2)) return 0;
    size_t pos = 0;
    for (size_t i = 0; i < n && pos + 1 < cap; i++) {
        uint16_t ch = u16[i];
        if (ch == 0) break;
        if (ch < 0x80) {
            out[pos++] = (char)ch;
        } else if (ch < 0x800 && pos + 2 < cap) {
            out[pos++] = (char)(0xc0 | (ch >> 6));
            out[pos++] = (char)(0x80 | (ch & 0x3f));
        } else if (pos + 3 < cap) {
            out[pos++] = (char)(0xe0 | (ch >> 12));
            out[pos++] = (char)(0x80 | ((ch >> 6) & 0x3f));
            out[pos++] = (char)(0x80 | (ch & 0x3f));
        } else {
            break;
        }
    }
    out[pos] = 0;
    return pos > 0;
}

static int parse_vtype(const char *s, int *out) {
    if (!strcmp(s, "u8"))  { *out = VAL_U8;  return 1; }
    if (!strcmp(s, "u16")) { *out = VAL_U16; return 1; }
    if (!strcmp(s, "u32")) { *out = VAL_U32; return 1; }
    if (!strcmp(s, "u64")) { *out = VAL_U64; return 1; }
    if (!strcmp(s, "i32") || !strcmp(s, "s32")) { *out = VAL_I32; return 1; }
    if (!strcmp(s, "i64") || !strcmp(s, "s64")) { *out = VAL_I64; return 1; }
    if (!strcmp(s, "f32")) { *out = VAL_F32; return 1; }
    if (!strcmp(s, "f64")) { *out = VAL_F64; return 1; }
    return 0;
}

static size_t vtype_size(int vt) {
    switch (vt) {
        case VAL_U8:  return 1;
        case VAL_U16: return 2;
        case VAL_U32: case VAL_I32: case VAL_F32: return 4;
        default: return 8;
    }
}

static int eval_scalar(int vtype, const uint8_t *raw, int op, int64_t ival, uint64_t uval, double fval) {
    if (vtype == VAL_F32 || vtype == VAL_F64) {
        double v = 0;
        if (vtype == VAL_F32) { float f; memcpy(&f, raw, 4); v = (double)f; }
        else memcpy(&v, raw, 8);
        if (isnan(v)) return 0;
        switch (op) {
            case OP_EQ: return fabs(v - fval) <= 1e-5;
            case OP_NE: return fabs(v - fval) >  1e-5;
            case OP_GE: return v >= fval;
            case OP_LE: return v <= fval;
            case OP_GT: return v >  fval;
            case OP_LT: return v <  fval;
            default:    return 0;
        }
    }
    if (vtype == VAL_I32 || vtype == VAL_I64) {
        int64_t v = 0;
        if (vtype == VAL_I32) { int32_t x; memcpy(&x, raw, 4); v = x; }
        else memcpy(&v, raw, 8);
        switch (op) {
            case OP_EQ:  return v == ival;
            case OP_NE:  return v != ival;
            case OP_GE:  return v >= ival;
            case OP_LE:  return v <= ival;
            case OP_GT:  return v >  ival;
            case OP_LT:  return v <  ival;
            case OP_BIT: return ((uint64_t)v & uval) == uval;
            default:     return 0;
        }
    }
    uint64_t v = 0;
    if (vtype == VAL_U8) v = raw[0];
    else if (vtype == VAL_U16) { uint16_t x; memcpy(&x, raw, 2); v = x; }
    else if (vtype == VAL_U32) { uint32_t x; memcpy(&x, raw, 4); v = x; }
    else memcpy(&v, raw, 8);
    switch (op) {
        case OP_EQ:  return v == uval;
        case OP_NE:  return v != uval;
        case OP_GE:  return v >= uval;
        case OP_LE:  return v <= uval;
        case OP_GT:  return v >  uval;
        case OP_LT:  return v <  uval;
        case OP_BIT: return (v & uval) == uval;
        default:     return 0;
    }
}

static const char *find_op(const char *s, int *out_op, size_t *out_oplen) {
    static const struct { const char *tok; int op; } ops[] = {
        { "==", OP_EQ }, { "!=", OP_NE }, { ">=", OP_GE }, { "<=", OP_LE },
        { ">",  OP_GT }, { "<",  OP_LT }, { "&",  OP_BIT },
    };
    for (const char *p = s; *p; p++) {
        // Skip "->" pointer dereference arrows so '>' inside "->" isn't treated as OP_GT
        if (p[0] == '-' && p[1] == '>') { p++; continue; }
        for (size_t i = 0; i < sizeof(ops) / sizeof(ops[0]); i++) {
            size_t l = strlen(ops[i].tok);
            if (!strncmp(p, ops[i].tok, l)) { *out_op = ops[i].op; *out_oplen = l; return p; }
        }
    }
    return NULL;
}

static int parse_mem_cond(const char *spec, mem_cond_t *c) {
    memset(c, 0, sizeof *c);
    char buf[256];
    strlcpy(buf, spec, sizeof buf);
    trim_ws(buf);
    char *p = buf;
    if (!strncmp(p, "delta:", 6)) { c->delta = 1; p += 6; }
    char *colon = strchr(p, ':');
    if (!colon) return 0;
    *colon = 0;
    if (!parse_vtype(p, &c->vtype)) return 0;
    p = colon + 1;
    size_t oplen = 0;
    const char *opp = find_op(p, &c->op, &oplen);
    if (!opp) return 0;
    char lhs[192], rhs[64];
    size_t llen = (size_t)(opp - p);
    if (llen == 0 || llen >= sizeof lhs) return 0;
    memcpy(lhs, p, llen); lhs[llen] = 0; trim_ws(lhs);
    strlcpy(rhs, opp + oplen, sizeof rhs); trim_ws(rhs);
    if (!rhs[0]) return 0;
    c->ival = strtoll(rhs, NULL, 0);
    c->uval = strtoull(rhs, NULL, 0);
    c->fval = strtod(rhs, NULL);

    // Parse base+off[->+off2...]
    char *arrow = strstr(lhs, "->");
    if (arrow) *arrow = 0;
    if (!strncmp(lhs, "main+", 5))       { c->base = BASE_MAIN;  c->off = strtoull(lhs + 5, NULL, 0); }
    else if (!strncmp(lhs, "heap+", 5))  { c->base = BASE_HEAP;  c->off = strtoull(lhs + 5, NULL, 0); }
    else if (!strncmp(lhs, "alias+", 6)) { c->base = BASE_ALIAS; c->off = strtoull(lhs + 6, NULL, 0); }
    else if (!strncmp(lhs, "aslr+", 5))  { c->base = BASE_ASLR;  c->off = strtoull(lhs + 5, NULL, 0); }
    else if (!strncmp(lhs, "abs+", 4))   { c->base = BASE_ABS;   c->off = strtoull(lhs + 4, NULL, 0); }
    else { c->base = BASE_ABS; c->off = strtoull(lhs, NULL, 0); }

    while (arrow && c->nderef < ACH_DEREF_MAX) {
        char *seg = arrow + 2;
        arrow = strstr(seg, "->");
        if (arrow) *arrow = 0;
        trim_ws(seg);
        c->deref[c->nderef++] = strtoll(seg, NULL, 0);
    }
    return 1;
}

static int parse_save_cond(const char *spec, save_cond_t *c) {
    memset(c, 0, sizeof *c);
    char buf[256];
    strlcpy(buf, spec, sizeof buf);
    trim_ws(buf);
    if (!strncmp(buf, "exists:", 7)) {
        c->kind = SAVE_EXISTS;
        strlcpy(c->relpath, buf + 7, sizeof c->relpath);
        trim_ws(c->relpath);
        return c->relpath[0] != 0;
    }
    if (!strncmp(buf, "contains:", 9)) {
        char *p = buf + 9;
        char *sep = strchr(p, ':');
        if (!sep) return 0;
        *sep = 0;
        c->kind = SAVE_CONTAINS;
        strlcpy(c->relpath, p, sizeof c->relpath); trim_ws(c->relpath);
        strlcpy(c->substr, sep + 1, sizeof c->substr);
        return c->relpath[0] != 0 && c->substr[0] != 0;
    }
    // <type>:<relpath>@<offset><op><val>
    char *colon = strchr(buf, ':');
    if (!colon) return 0;
    *colon = 0;
    if (!parse_vtype(buf, &c->vtype)) return 0;
    char *rest = colon + 1;
    char *at = strchr(rest, '@');
    if (!at) return 0;
    *at = 0;
    c->kind = SAVE_OFFSET;
    strlcpy(c->relpath, rest, sizeof c->relpath); trim_ws(c->relpath);
    char *expr = at + 1;
    size_t oplen = 0;
    const char *opp = find_op(expr, &c->op, &oplen);
    if (!opp) return 0;
    char off_s[48], val_s[64];
    size_t olen = (size_t)(opp - expr);
    if (!olen || olen >= sizeof off_s) return 0;
    memcpy(off_s, expr, olen); off_s[olen] = 0; trim_ws(off_s);
    strlcpy(val_s, opp + oplen, sizeof val_s); trim_ws(val_s);
    if (!val_s[0]) return 0;
    c->off = strtoull(off_s, NULL, 0);
    c->ival = strtoll(val_s, NULL, 0);
    c->uval = strtoull(val_s, NULL, 0);
    c->fval = strtod(val_s, NULL);
    return c->relpath[0] != 0;
}

static void parse_trigger(ach_entry_t *e, const char *trig) {
    e->trig_kind = TRIG_HOOK;
    strlcpy(e->hook_id, e->info.id, sizeof e->hook_id);
    e->nmem = 0;
    e->nsave = 0;
    if (!trig || !*trig || !strcmp(trig, "hook")) return;
    if (!strncmp(trig, "hook:", 5)) {
        strlcpy(e->hook_id, trig + 5, sizeof e->hook_id);
        trim_ws(e->hook_id);
        return;
    }
    if (!strncmp(trig, "mem:", 4)) {
        e->trig_kind = TRIG_MEM;
        char tmp[512];
        strlcpy(tmp, trig + 4, sizeof tmp);
        char *cur = tmp;
        while (cur && *cur && e->nmem < ACH_CONDS_MAX) {
            char *amp = strstr(cur, "&&");
            if (amp) *amp = 0;
            if (parse_mem_cond(cur, &e->mem[e->nmem])) e->nmem++;
            cur = amp ? amp + 2 : NULL;
        }
        if (e->nmem > 0) g_has_mem = 1;
        return;
    }
    if (!strncmp(trig, "save:", 5)) {
        e->trig_kind = TRIG_SAVE;
        char tmp[512];
        strlcpy(tmp, trig + 5, sizeof tmp);
        char *cur = tmp;
        while (cur && *cur && e->nsave < ACH_CONDS_MAX) {
            char *amp = strstr(cur, "&&");
            if (amp) *amp = 0;
            if (parse_save_cond(cur, &e->save[e->nsave])) e->nsave++;
            cur = amp ? amp + 2 : NULL;
        }
        if (e->nsave > 0) g_has_save = 1;
        return;
    }
}

static int find_ach_locked(const char *id) {
    for (int i = 0; i < g_nach; i++) {
        if (!strcmp(g_ach[i].info.id, id)) return i;
    }
    return -1;
}

// ---------- catalog loader (TSV) ----------

static char *read_small_file(const char *path, size_t max_bytes) {
    FILE *fp = fopen(path, "rb");
    if (!fp) return NULL;
    if (fseek(fp, 0, SEEK_END) != 0) { fclose(fp); return NULL; }
    long sz = ftell(fp);
    if (sz <= 0 || (size_t)sz > max_bytes) { fclose(fp); return NULL; }
    if (fseek(fp, 0, SEEK_SET) != 0) { fclose(fp); return NULL; }
    char *buf = malloc((size_t)sz + 1);
    if (!buf) { fclose(fp); return NULL; }
    size_t got = fread(buf, 1, (size_t)sz, fp);
    fclose(fp);
    buf[got] = 0;
    return buf;
}

static int parse_tsv_locked(char *buf, const char *path) {
    if (!buf) return 0;
    int added = 0;
    char *cur = buf;
    while (cur && *cur) {
        char *nl = strchr(cur, '\n');
        if (nl) *nl = 0;
        char *line = cur;
        cur = nl ? nl + 1 : NULL;
        size_t len = strlen(line);
        while (len && (line[len - 1] == '\r' || line[len - 1] == '\n')) line[--len] = 0;
        if (!len || line[0] == '#') continue;
        // Skip header row if present
        if (!strncmp(line, "id\t", 3) || !strncmp(line, "ID\t", 3)) continue;
        char *cols[6] = {0};
        int nc = 0;
        char *p = line;
        while (nc < 6) {
            cols[nc++] = p;
            char *tab = strchr(p, '\t');
            if (!tab) break;
            *tab = 0;
            p = tab + 1;
        }
        if (nc < 3) continue;
        trim_ws(cols[0]); trim_ws(cols[1]); trim_ws(cols[2]);
        if (!cols[0][0] || !cols[1][0]) continue;
        int idx = find_ach_locked(cols[0]);
        if (idx < 0) {
            if (g_nach >= ACH_MAX) continue;
            idx = g_nach++;
            memset(&g_ach[idx], 0, sizeof g_ach[idx]);
            strlcpy(g_ach[idx].info.id, cols[0], sizeof g_ach[idx].info.id);
        }
        ach_entry_t *e = &g_ach[idx];
        strlcpy(e->info.title, cols[1], sizeof e->info.title);
        strlcpy(e->info.desc,  cols[2], sizeof e->info.desc);
        e->info.global_pct = (nc >= 4 && cols[3][0]) ? strtof(cols[3], NULL) : 0.0f;
        e->info.hidden = (nc >= 5 && cols[4][0]) ? (atoi(cols[4]) != 0) : 0;
        if (nc >= 6) trim_ws(cols[5]);
        parse_trigger(e, nc >= 6 ? cols[5] : NULL);
        added++;
    }
    if (added) LOG("achievements: loaded %d entries from %s", added, path);
    return added;
}

// ---------- JSON persistence (atomic write on serial queue) ----------

static void json_escape(FILE *fp, const char *s) {
    fputc('"', fp);
    for (; *s; s++) {
        if (*s == '"' || *s == '\\') { fputc('\\', fp); fputc(*s, fp); }
        else if ((unsigned char)*s >= 0x20) fputc(*s, fp);
    }
    fputc('"', fp);
}

typedef struct {
    char id[64];
    int64_t ts;
} save_rec_t;

static void schedule_state_save_locked(void) {
    if (!g_state_path[0] || !g_io_q) return;
    int cnt = 0;
    for (int i = 0; i < g_nach; i++) if (g_ach[i].info.unlocked) cnt++;
    save_rec_t *recs = cnt ? malloc((size_t)cnt * sizeof *recs) : NULL;
    int k = 0;
    for (int i = 0; i < g_nach && k < cnt; i++) {
        if (g_ach[i].info.unlocked) {
            strlcpy(recs[k].id, g_ach[i].info.id, sizeof recs[k].id);
            recs[k].ts = g_ach[i].info.unlocked_at;
            k++;
        }
    }
    char *path = strdup(g_state_path);
    char *dir  = strdup(g_ach_dir);
    char *tid  = strdup(g_title_id);
    if (!path || !dir || !tid) { free(path); free(dir); free(tid); free(recs); return; }
    dispatch_async(g_io_q, ^{
        mkdir_p(dir);
        char tmp[1040];
        snprintf(tmp, sizeof tmp, "%s.tmp", path);
        FILE *fp = fopen(tmp, "w");
        if (fp) {
            fprintf(fp, "{\n  \"title_id\": "); json_escape(fp, tid);
            fprintf(fp, ",\n  \"unlocked\": {\n");
            for (int i = 0; i < k; i++) {
                fprintf(fp, "    "); json_escape(fp, recs[i].id);
                fprintf(fp, ": %lld%s\n", (long long)recs[i].ts, (i + 1 < k) ? "," : "");
            }
            fprintf(fp, "  }\n}\n");
            fclose(fp);
            rename(tmp, path);
        }
        free(path); free(dir); free(tid); free(recs);
    });
}

// ---------- humanize fallback title for auto-discovered hooks ----------

static void humanize_id(const char *id, char *out, size_t cap) {
    // Strip leading numeric prefix like "01_"
    const char *p = id;
    while (*p && isdigit((unsigned char)*p)) p++;
    if (*p == '_' || *p == '-') p++;
    if (!*p) p = id;
    size_t k = 0;
    int cap_next = 1;
    for (; *p && k + 1 < cap; p++) {
        if (*p == '_' || *p == '-') {
            if (k && out[k - 1] != ' ') out[k++] = ' ';
            cap_next = 1;
        } else {
            out[k++] = cap_next ? (char)toupper((unsigned char)*p) : *p;
            cap_next = 0;
        }
    }
    out[k] = 0;
}

static void parse_state_locked(char *buf) {
    if (!buf) return;

    // Minimal parser for "unlocked": { "id": timestamp, ... }
    char *u = strstr(buf, "\"unlocked\"");
    if (!u) return;
    char *brace = strchr(u, '{');
    if (!brace) return;
    char *end_brace = strchr(brace + 1, '}');
    if (!end_brace) return;
    char *p = brace + 1;
    int restored = 0;
    while (p < end_brace && *p) {
        char *q1 = strchr(p, '"');
        if (!q1 || q1 >= end_brace) break;
        char id[64];
        size_t idlen = 0;
        char *q2 = q1 + 1;
        while (q2 < end_brace && *q2 && *q2 != '"') {
            if (*q2 == '\\' && q2 + 1 < end_brace) q2++;
            if (idlen + 1 < sizeof id) id[idlen++] = *q2;
            q2++;
        }
        if (q2 >= end_brace || *q2 != '"') break;
        id[idlen] = 0;
        char *colon = strchr(q2 + 1, ':');
        if (!colon || colon >= end_brace) break;
        int64_t ts = strtoll(colon + 1, &p, 10);
        int idx = find_ach_locked(id);
        if (idx >= 0) {
            g_ach[idx].info.unlocked = 1;
            g_ach[idx].info.unlocked_at = ts;
            restored++;
        } else if (g_nach < ACH_MAX && id[0]) {
            // Preserve unlocks even if an auto-discovered achievement hasn't fired yet
            ach_entry_t *e = &g_ach[g_nach++];
            memset(e, 0, sizeof *e);
            strlcpy(e->info.id, id, sizeof e->info.id);
            humanize_id(id, e->info.title, sizeof e->info.title);
            strlcpy(e->info.desc, "Unlocked in game", sizeof e->info.desc);
            e->info.global_pct = 0.0f;
            e->info.unlocked = 1;
            e->info.unlocked_at = ts;
            e->trig_kind = TRIG_HOOK;
            strlcpy(e->hook_id, id, sizeof e->hook_id);
            restored++;
        }
    }
    if (restored) LOG("achievements: restored %d unlocked from %s", restored, g_state_path);
}

// ---------- unlock core ----------

int dm_ach_unlock_id(const char *id) {
    if (!id || !*id || !g_ach_enabled) return 0;
    char n_id[64], n_title[128], n_desc[256];
    float n_pct = 0.0f;
    int newly = 0;

    pthread_mutex_lock(&g_ach_lock);
    int idx = -1;
    for (int i = 0; i < g_nach; i++) {
        if (!strcmp(g_ach[i].info.id, id) || (g_ach[i].trig_kind == TRIG_HOOK && !strcmp(g_ach[i].hook_id, id))) {
            idx = i;
            break;
        }
    }
    if (idx < 0 && g_nach < ACH_MAX) {
        // Auto-register hooked achievement IDs for games without a hand-written catalog
        idx = g_nach++;
        ach_entry_t *e = &g_ach[idx];
        memset(e, 0, sizeof *e);
        strlcpy(e->info.id, id, sizeof e->info.id);
        humanize_id(id, e->info.title, sizeof e->info.title);
        strlcpy(e->info.desc, "Unlocked in game", sizeof e->info.desc);
        e->info.global_pct = 0.0f;
        e->trig_kind = TRIG_HOOK;
        strlcpy(e->hook_id, id, sizeof e->hook_id);
        LOG("achievements: auto-registered hook ID %s -> \"%s\"", id, e->info.title);
    }
    if (idx >= 0 && !g_ach[idx].info.unlocked) {
        g_ach[idx].info.unlocked = 1;
        g_ach[idx].info.unlocked_at = (int64_t)time(NULL);
        strlcpy(n_id, g_ach[idx].info.id, sizeof n_id);
        strlcpy(n_title, g_ach[idx].info.title, sizeof n_title);
        strlcpy(n_desc, g_ach[idx].info.desc, sizeof n_desc);
        n_pct = g_ach[idx].info.global_pct;
        newly = 1;
        schedule_state_save_locked();
    }
    pthread_mutex_unlock(&g_ach_lock);

    if (newly) {
        LOG("achievements: UNLOCKED [%s] \"%s\" (%.1f%%)", n_id, n_title, n_pct);
        front_achievement_unlocked(n_id, n_title, n_desc, n_pct);
    }
    return newly;
}

// ---------- Trigger 1: OBS_ACHIEVEMENT observation gate ----------
// param encoding (upper bits of gate arg in patch_nso.py; low 4 bits select mode):
//   0: C string in x0
//   1: GameMaker Studio 2 YYC script ABI (self, other, result, int argc [w3], RValue **argv [x4])
//      argv[0] -> RValue { RefString *pRefString @ +0, uint32_t kind @ +12 == 1 }, RefString->m_thing @ +0
//   2: C string in x1
//   3: unsigned integer ID in x0
//   4: Unity IL2CPP Il2CppString* in x0 (static C# method: Unlock(string id))
//   5: Unity IL2CPP Il2CppString* in x1 (instance C# method: this.Unlock(string id))
//   6: Unity IL2CPP Il2CppString* field on object in regs[obj_reg] + field_off, gated by bool in regs[bool_reg]:
//      bits 4..8:   obj_reg  (0..28)
//      bits 9..13:  bool_reg (0..28 = require (regs[bool_reg] & 1) != 0; 31 = unconditional)
//      bits 14..22: field_off >> 3 (8-byte aligned offset up to 0xff8)
static void obs_achievement_hit(uint64_t *regs, int param) {
    if (!g_ach_enabled) return;
    char id[64];
    id[0] = 0;

    int mode = param & 0xf;
    if (mode == 0) {
        if (!guest_read_cstr(regs[0], id, sizeof id)) return;
    } else if (mode == 1) {
        int32_t argc = (int32_t)(regs[3] & 0xffffffffu);
        uint64_t argv = regs[4];
        if (argc < 1 || argv < 0x1000) return;
        uint64_t rval_ptr = 0;
        if (!guest_read_bytes(argv, &rval_ptr, 8) || rval_ptr < 0x1000) return;
        uint8_t rval[16];
        if (!guest_read_bytes(rval_ptr, rval, 16)) return;
        uint64_t ref_ptr = 0;
        uint32_t kind = 0;
        memcpy(&ref_ptr, rval, 8);
        memcpy(&kind, rval + 12, 4);
        if ((kind & 0xffffffu) != 1u || ref_ptr < 0x1000) return;   // VALUE_STRING = 1
        uint64_t cstr_ptr = 0;
        if (!guest_read_bytes(ref_ptr, &cstr_ptr, 8) || cstr_ptr < 0x1000) return;
        if (!guest_read_cstr(cstr_ptr, id, sizeof id)) return;
    } else if (mode == 2) {
        if (!guest_read_cstr(regs[1], id, sizeof id)) return;
    } else if (mode == 3) {
        snprintf(id, sizeof id, "%llu", (unsigned long long)regs[0]);
    } else if (mode == 4) {
        if (!guest_read_il2cpp_str(regs[0], id, sizeof id)) return;
    } else if (mode == 5) {
        if (!guest_read_il2cpp_str(regs[1], id, sizeof id)) return;
    } else if (mode == 6) {
        int obj_reg  = (param >> 4) & 0x1f;
        int bool_reg = (param >> 9) & 0x1f;
        uint64_t field_off = (uint64_t)((param >> 14) & 0x1ff) * 8u;
        if (obj_reg > 28) return;
        if (bool_reg <= 28 && (regs[bool_reg] & 1u) == 0) return;
        uint64_t obj = regs[obj_reg];
        if (obj < 0x1000) return;
        uint64_t str_ptr = 0;
        if (!guest_read_bytes(obj + field_off, &str_ptr, 8)) return;
        if (!guest_read_il2cpp_str(str_ptr, id, sizeof id)) return;
    } else {
        return;
    }

    // Sanity check printable ASCII/UTF-8 non-empty ID
    if (!id[0] || (unsigned char)id[0] < 0x20) return;
    dm_ach_unlock_id(id);
}

// ---------- Trigger 2: RetroAchievements-style memory watcher ----------

static uint64_t resolve_mem_base(int base) {
    if (base == BASE_MAIN) return g_main_mod ? (uintptr_t)g_main_mod->base : 0;
    if (base == BASE_HEAP) { uint64_t hb = 0; size_t hopen = 0; dm_guest_heap_range(&hb, &hopen); return hb && hopen ? hb : 0; }
    if (base == BASE_ALIAS) { uint8_t *b = NULL; size_t sz = 0; svc_alias_range(&b, &sz); return (uintptr_t)b; }
    if (base == BASE_ASLR)  { uint8_t *b = NULL; size_t sz = 0; svc_guest_range(&b, &sz); return (uintptr_t)b; }
    return 0;
}

static int eval_mem_cond(mem_cond_t *c) {
    uint64_t addr = c->off;
    if (c->base != BASE_ABS) {
        uint64_t b = resolve_mem_base(c->base);
        if (!b) return 0;
        addr = b + c->off;
    }
    for (int i = 0; i < c->nderef; i++) {
        uint64_t ptr = 0;
        if (!guest_read_bytes(addr, &ptr, 8) || ptr < 0x1000) return 0;
        addr = (uint64_t)((int64_t)ptr + c->deref[i]);
    }
    uint8_t raw[8] = {0};
    if (!guest_read_bytes(addr, raw, vtype_size(c->vtype))) return 0;
    int matched = eval_scalar(c->vtype, raw, c->op, c->ival, c->uval, c->fval);
    if (c->delta) {
        int fire = c->prev_valid && !c->prev_match && matched;
        c->prev_valid = 1;
        c->prev_match = matched;
        return fire;
    }
    return matched;
}

void dm_ach_present(void) {
    if (!g_ach_enabled || !g_has_mem) return;
    // Collect newly unlocked IDs while locked, notify outside lock
    char fired[16][64];
    int nfired = 0;

    pthread_mutex_lock(&g_ach_lock);
    for (int i = 0; i < g_nach; i++) {
        ach_entry_t *e = &g_ach[i];
        if (e->info.unlocked || e->trig_kind != TRIG_MEM || e->nmem == 0) continue;
        int all_ok = 1;
        // Evaluate every condition so delta: trackers stay in sync across && chains
        for (int j = 0; j < e->nmem; j++) {
            if (!eval_mem_cond(&e->mem[j])) all_ok = 0;
        }
        if (all_ok && nfired < 16) {
            strlcpy(fired[nfired++], e->info.id, sizeof fired[0]);
        }
    }
    pthread_mutex_unlock(&g_ach_lock);

    for (int i = 0; i < nfired; i++) dm_ach_unlock_id(fired[i]);
}

// ---------- Trigger 3: Save-file watcher ----------

static int eval_save_cond(const char *dir, const save_cond_t *c) {
    if (!dir || !*dir) return 0;
    char full[1024];
    snprintf(full, sizeof full, "%s/%s", dir, c->relpath);
    struct stat st;
    if (stat(full, &st) != 0 || !S_ISREG(st.st_mode)) return 0;
    if (c->kind == SAVE_EXISTS) return 1;

    FILE *fp = fopen(full, "rb");
    if (!fp) return 0;
    int ok = 0;
    if (c->kind == SAVE_OFFSET) {
        size_t vsz = vtype_size(c->vtype);
        if (st.st_size >= 0 && vsz <= (uint64_t)st.st_size && c->off <= (uint64_t)st.st_size - vsz && fseeko(fp, (off_t)c->off, SEEK_SET) == 0) {
            uint8_t raw[8] = {0};
            if (fread(raw, 1, vsz, fp) == vsz) ok = eval_scalar(c->vtype, raw, c->op, c->ival, c->uval, c->fval);
        }
    } else if (c->kind == SAVE_CONTAINS) {
        size_t sz = (size_t)st.st_size;
        if (sz > 0 && sz <= 8 * 1024 * 1024) {
            char *buf = malloc(sz + 1);
            if (buf) {
                size_t got = fread(buf, 1, sz, fp);
                buf[got] = 0;
                // Binary-safe memmem search so null bytes in binary/GMS2 saves don't cut off the scan
                ok = memmem(buf, got, c->substr, strlen(c->substr)) != NULL;
                free(buf);
            }
        }
    }
    fclose(fp);
    return ok;
}

void dm_ach_save_committed(const char *commit_dir) {
    if (!g_ach_enabled || !g_has_save || !commit_dir || !*commit_dir) return;
    char fired[32][64];
    int nfired = 0;

    pthread_mutex_lock(&g_ach_lock);
    for (int i = 0; i < g_nach; i++) {
        ach_entry_t *e = &g_ach[i];
        if (e->info.unlocked || e->trig_kind != TRIG_SAVE || e->nsave == 0) continue;
        int all_ok = 1;
        for (int j = 0; j < e->nsave; j++) {
            if (!eval_save_cond(commit_dir, &e->save[j])) { all_ok = 0; break; }
        }
        if (all_ok && nfired < 32) strlcpy(fired[nfired++], e->info.id, sizeof fired[0]);
    }
    pthread_mutex_unlock(&g_ach_lock);

    for (int i = 0; i < nfired; i++) dm_ach_unlock_id(fired[i]);
}

// ---------- Initialization & query API ----------

void dm_ach_init(const char *dm_dir) {
    pthread_mutex_lock(&g_ach_lock);
    if (g_ach_inited) { pthread_mutex_unlock(&g_ach_lock); return; }
    g_ach_inited = 1;

    const char *env_on = getenv("DM_ACHIEVEMENTS");
    if (env_on && !strcmp(env_on, "0")) {
        g_ach_enabled = 0;
        pthread_mutex_unlock(&g_ach_lock);
        return;
    }

    g_io_q = dispatch_queue_create("org.nxnative.achievements.io", DISPATCH_QUEUE_SERIAL);
    strlcpy(g_title_id, DM_GAME_ID, sizeof g_title_id);

    // Find main module for mem: triggers
    for (int i = 0; i < g_nmod; i++) {
        if (!strcmp(g_mod[i].name, "main")) { g_main_mod = &g_mod[i]; break; }
    }

    // Determine storage directory: DM_ACHIEVEMENTS_DIR, else beside DM_SAVE, else DM_ROOT/achievements
    const char *adir = getenv("DM_ACHIEVEMENTS_DIR");
    if (adir && *adir) {
        strlcpy(g_ach_dir, adir, sizeof g_ach_dir);
    } else {
        const char *save = getenv("DM_SAVE");
        const char *root = getenv("DM_ROOT");
        if (save && *save) {
            snprintf(g_ach_dir, sizeof g_ach_dir, "%s/../achievements", save);
        } else if (root && *root) {
            snprintf(g_ach_dir, sizeof g_ach_dir, "%s/achievements", root);
        } else {
            strlcpy(g_ach_dir, "achievements", sizeof g_ach_dir);
        }
    }
    snprintf(g_state_path, sizeof g_state_path, "%s/%s.json", g_ach_dir, g_title_id);
    snprintf(g_user_icons_dir, sizeof g_user_icons_dir, "%s/icons", g_ach_dir);

    // Compute paths, then read files outside g_ach_lock to avoid blocking I/O in a critical section
    char p_bundled[1024] = {0}, p_user_tid[1024] = {0}, p_user_def[1024] = {0}, p_state[1024] = {0};
    if (dm_dir && *dm_dir) {
        snprintf(g_icons_dir, sizeof g_icons_dir, "%s/achievements_icons", dm_dir);
        snprintf(p_bundled, sizeof p_bundled, "%s/achievements.tsv", dm_dir);
    }
    snprintf(p_user_tid, sizeof p_user_tid, "%s/%s.tsv", g_ach_dir, g_title_id);
    snprintf(p_user_def, sizeof p_user_def, "%s/achievements.tsv", g_ach_dir);
    strlcpy(p_state, g_state_path, sizeof p_state);
    pthread_mutex_unlock(&g_ach_lock);

    char *b_bundled  = p_bundled[0] ? read_small_file(p_bundled, 512 * 1024) : NULL;
    char *b_user_tid = read_small_file(p_user_tid, 512 * 1024);
    char *b_user_def = read_small_file(p_user_def, 512 * 1024);
    char *b_state    = p_state[0] ? read_small_file(p_state, 256 * 1024) : NULL;

    pthread_mutex_lock(&g_ach_lock);
    // Load bundled catalog first, then user overrides/additions, then persisted unlock state
    parse_tsv_locked(b_bundled, p_bundled);
    parse_tsv_locked(b_user_tid, p_user_tid);
    parse_tsv_locked(b_user_def, p_user_def);
    parse_state_locked(b_state);

    // Register observation gate callback if any module contains OBS_ACHIEVEMENT
    if (gate_obs_present(OBS_ACHIEVEMENT)) {
        gate_obs_set(OBS_ACHIEVEMENT, obs_achievement_hit);
        LOG("achievements: OBS_ACHIEVEMENT hook active (%d catalog entries)", g_nach);
    } else if (g_nach > 0) {
        LOG("achievements: ready (%d entries, mem=%d, save=%d)", g_nach, g_has_mem, g_has_save);
    }

    int has_save = g_has_save;
    pthread_mutex_unlock(&g_ach_lock);
    free(b_bundled); free(b_user_tid); free(b_user_def); free(b_state);

    // If save: triggers exist and a committed save is already on disk, sync them immediately
    const char *save = getenv("DM_SAVE");
    if (has_save && save && *save) dm_ach_save_committed(save);
}

int dm_ach_count(void) {
    pthread_mutex_lock(&g_ach_lock);
    int n = g_nach;
    pthread_mutex_unlock(&g_ach_lock);
    return n;
}

int dm_ach_unlocked_count(void) {
    pthread_mutex_lock(&g_ach_lock);
    int n = 0;
    for (int i = 0; i < g_nach; i++) if (g_ach[i].info.unlocked) n++;
    pthread_mutex_unlock(&g_ach_lock);
    return n;
}

int dm_ach_get(int index, dm_ach_info_t *out) {
    if (!out) return 0;
    pthread_mutex_lock(&g_ach_lock);
    int ok = (index >= 0 && index < g_nach);
    if (ok) *out = g_ach[index].info;
    pthread_mutex_unlock(&g_ach_lock);
    return ok;
}

void dm_ach_reset_all(void) {
    pthread_mutex_lock(&g_ach_lock);
    for (int i = 0; i < g_nach; i++) {
        g_ach[i].info.unlocked = 0;
        g_ach[i].info.unlocked_at = 0;
    }
    schedule_state_save_locked();
    pthread_mutex_unlock(&g_ach_lock);
    LOG("achievements: reset all unlocked state");
}

const char *dm_ach_game_name(void) {
    return DM_GAME_NAME;
}

const char *dm_ach_icons_dir(void) {
    return g_icons_dir;
}

const char *dm_ach_user_icons_dir(void) {
    return g_user_icons_dir;
}
