// Built-in host achievements system (hle_achievements.c): supports any Switch game via
// declarative achievements.tsv catalogs (bundled in dm/ or user-placed in Documents/achievements/)
// with three trigger types:
//   - hook: observation gate OBS_ACHIEVEMENT placed on a game's internal achievement unlock function
//           (zero runtime code patching; works on both iOS and macOS)
//   - mem:  RetroAchievements-style per-frame guest memory watchers (main/heap/alias pointer chains)
//   - save: save-file watchers checked on every nn::fs::Commit and initial mount
#pragma once
#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    char id[64];
    char title[128];
    char desc[256];
    float global_pct;      // Steam global player unlock % (0.0..100.0); <= 0 when unknown
    int hidden;
    int unlocked;
    int64_t unlocked_at;   // Unix timestamp (seconds), 0 when locked
} dm_ach_info_t;

// Lifecycle (called by host: main.c, hle_os.c, hle_fs.c)
void dm_ach_init(const char *dm_dir);
void dm_ach_present(void);
void dm_ach_save_committed(const char *commit_dir);

// Programmatic unlock (by achievement ID, thread-safe, deduplicated)
int dm_ach_unlock_id(const char *id);

// Read-only query API for iOS / macOS UI (thread-safe)
int dm_ach_count(void);
int dm_ach_unlocked_count(void);
int dm_ach_get(int index, dm_ach_info_t *out);   // 1 on valid index, 0 otherwise
void dm_ach_reset_all(void);                     // clears all unlock state for the current game
const char *dm_ach_game_name(void);
const char *dm_ach_icons_dir(void);              // bundled <dm_dir>/achievements_icons (may be "")
const char *dm_ach_user_icons_dir(void);         // user-placed <DM_ACHIEVEMENTS_DIR>/icons (may be "")

// Front-end notification hook (weak default in hle_achievements.c logs to stderr;
// strong implementations in DmAchievementsUI.m / front_mac.m show native toast banners).
// Called from any thread; front end must dispatch to the main thread without blocking.
void front_achievement_unlocked(const char *id, const char *title, const char *desc, float global_pct);

#ifdef __cplusplus
}
#endif
