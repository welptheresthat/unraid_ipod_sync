/*
 * ipod-db-sync: Lightweight native libgpod helper for unraid_ipod_sync.
 *
 * Reads a JSON manifest produced by sync.py and writes a complete, signed
 * iTunesDB + ArtworkDB (with hash58 support for iPod Classic 6th/7th Gen)
 * to the mounted iPod filesystem.
 */

#include <errno.h>
#include <glib.h>
#include <gpod/itdb.h>
#include <jansson.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s --mountpoint <dir> --manifest <file.json> "
            "[--guid <16-hex-chars>] [--model <ModelNumStr>]\n",
            prog);
}

static bool ensure_dir(const char *path) {
    if (g_mkdir_with_parents(path, 0755) != 0) {
        fprintf(stderr, "Failed to create directory %s: %s\n", path, strerror(errno));
        return false;
    }
    return true;
}

static char *format_guid(const char *raw_guid) {
    if (!raw_guid || raw_guid[0] == '\0') {
        return NULL;
    }
    if (g_str_has_prefix(raw_guid, "0x") || g_str_has_prefix(raw_guid, "0X")) {
        return g_strdup(raw_guid);
    }
    return g_strdup_printf("0x%s", raw_guid);
}

static const char *json_str_or_empty(json_t *obj, const char *key) {
    json_t *val = json_object_get(obj, key);
    if (val && json_is_string(val)) {
        return json_string_value(val);
    }
    return "";
}

static json_int_t json_int_or_zero(json_t *obj, const char *key) {
    json_t *val = json_object_get(obj, key);
    if (val && json_is_integer(val)) {
        return json_integer_value(val);
    }
    return 0;
}

static bool json_bool_or_false(json_t *obj, const char *key) {
    json_t *val = json_object_get(obj, key);
    if (val && json_is_boolean(val)) {
        return json_boolean_value(val);
    }
    return false;
}

int main(int argc, char **argv) {
    const char *mountpoint = NULL;
    const char *manifest_path = NULL;
    const char *guid_arg = NULL;
    const char *model_arg = "xC297"; /* iPod Classic 7th Gen 160GB default fallback */

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mountpoint") == 0 && i + 1 < argc) {
            mountpoint = argv[++i];
        } else if (strcmp(argv[i], "--manifest") == 0 && i + 1 < argc) {
            manifest_path = argv[++i];
        } else if (strcmp(argv[i], "--guid") == 0 && i + 1 < argc) {
            guid_arg = argv[++i];
        } else if (strcmp(argv[i], "--model") == 0 && i + 1 < argc) {
            model_arg = argv[++i];
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            print_usage(argv[0]);
            return 0;
        } else {
            fprintf(stderr, "Unknown argument: %s\n", argv[i]);
            print_usage(argv[0]);
            return 2;
        }
    }

    if (!mountpoint || !manifest_path) {
        print_usage(argv[0]);
        return 2;
    }

    /* Load JSON manifest */
    json_error_t jerr;
    json_t *root = json_load_file(manifest_path, 0, &jerr);
    if (!root) {
        fprintf(stderr, "Failed to parse manifest %s (line %d): %s\n",
                manifest_path, jerr.line, jerr.text);
        return 1;
    }

    json_t *tracks_arr = json_object_get(root, "tracks");
    if (!tracks_arr || !json_is_array(tracks_arr)) {
        fprintf(stderr, "Manifest missing 'tracks' array\n");
        json_decref(root);
        return 1;
    }

    /* Ensure required iPod_Control directories exist */
    char *itunes_dir = g_build_filename(mountpoint, "iPod_Control", "iTunes", NULL);
    char *device_dir = g_build_filename(mountpoint, "iPod_Control", "Device", NULL);
    char *artwork_dir = g_build_filename(mountpoint, "iPod_Control", "Artwork", NULL);
    char *music_dir = g_build_filename(mountpoint, "iPod_Control", "Music", NULL);

    bool dirs_ok = ensure_dir(itunes_dir) && ensure_dir(device_dir) &&
                   ensure_dir(artwork_dir) && ensure_dir(music_dir);
    g_free(itunes_dir);
    g_free(device_dir);
    g_free(artwork_dir);
    g_free(music_dir);

    if (!dirs_ok) {
        json_decref(root);
        return 1;
    }

    /* Initialize a clean iTunesDB bound to the mountpoint */
    Itdb_iTunesDB *itdb = itdb_new();
    itdb_set_mountpoint(itdb, mountpoint);

    /* Ensure SysInfo has FirewireGuid and ModelNumStr for hash58 + artwork support */
    bool sysinfo_dirty = false;
    char *formatted_guid = format_guid(guid_arg);
    if (formatted_guid) {
        char *existing_guid = itdb_device_get_sysinfo(itdb->device, "FirewireGuid");
        if (!existing_guid || g_ascii_strcasecmp(existing_guid, formatted_guid) != 0) {
            itdb_device_set_sysinfo(itdb->device, "FirewireGuid", formatted_guid);
            sysinfo_dirty = true;
            printf("Set FirewireGuid=%s\n", formatted_guid);
        }
        g_free(existing_guid);
        g_free(formatted_guid);
    } else {
        char *existing_guid = itdb_device_get_sysinfo(itdb->device, "FirewireGuid");
        if (!existing_guid) {
            fprintf(stderr,
                    "WARNING: No FirewireGuid found in SysInfo and no --guid provided. "
                    "iPod Classic 6th/7th Gen requires FirewireGuid for hash58 signing!\n");
        } else {
            printf("Using existing FirewireGuid=%s from SysInfo\n", existing_guid);
            g_free(existing_guid);
        }
    }

    char *existing_model = itdb_device_get_sysinfo(itdb->device, "ModelNumStr");
    if (!existing_model && model_arg && model_arg[0] != '\0') {
        itdb_device_set_sysinfo(itdb->device, "ModelNumStr", model_arg);
        sysinfo_dirty = true;
        printf("Set fallback ModelNumStr=%s\n", model_arg);
    } else if (existing_model) {
        printf("Detected existing ModelNumStr=%s\n", existing_model);
        g_free(existing_model);
    }

    if (sysinfo_dirty) {
        GError *sys_err = NULL;
        if (!itdb_device_write_sysinfo(itdb->device, &sys_err)) {
            fprintf(stderr, "WARNING: Failed to write SysInfo: %s\n",
                    sys_err ? sys_err->message : "unknown");
            if (sys_err) g_error_free(sys_err);
        }
    }

    const char *ipod_name = json_str_or_empty(root, "ipod_name");
    if (ipod_name[0] == '\0') {
        ipod_name = "iPod";
    }

    /* Master playlist (required) */
    Itdb_Playlist *mpl = itdb_playlist_new(ipod_name, FALSE);
    itdb_playlist_set_mpl(mpl);
    itdb_playlist_add(itdb, mpl, -1);

    size_t track_count = json_array_size(tracks_arr);
    Itdb_Track **track_ptrs = g_new0(Itdb_Track *, track_count > 0 ? track_count : 1);
    time_t now = time(NULL);
    size_t art_attached = 0;

    for (size_t i = 0; i < track_count; i++) {
        json_t *t = json_array_get(tracks_arr, i);
        if (!json_is_object(t)) continue;

        Itdb_Track *track = itdb_track_new();
        track->title = g_strdup(json_str_or_empty(t, "title"));
        track->artist = g_strdup(json_str_or_empty(t, "artist"));
        track->album = g_strdup(json_str_or_empty(t, "album"));
        track->albumartist = g_strdup(json_str_or_empty(t, "albumartist"));
        track->genre = g_strdup(json_str_or_empty(t, "genre"));
        track->composer = g_strdup(json_str_or_empty(t, "composer"));
        track->comment = g_strdup(json_str_or_empty(t, "comment"));
        track->filetype = g_strdup(json_str_or_empty(t, "filetype"));
        track->ipod_path = g_strdup(json_str_or_empty(t, "ipod_path"));

        track->size = (guint32)json_int_or_zero(t, "size");
        track->tracklen = (gint32)json_int_or_zero(t, "duration_ms");
        track->bitrate = (gint32)json_int_or_zero(t, "bitrate");
        track->samplerate = (guint16)json_int_or_zero(t, "samplerate");
        track->track_nr = (gint32)json_int_or_zero(t, "track_nr");
        track->tracks = (gint32)json_int_or_zero(t, "tracks_total");
        track->cd_nr = (gint32)json_int_or_zero(t, "disc_nr");
        track->cds = (gint32)json_int_or_zero(t, "discs_total");
        track->year = (gint32)json_int_or_zero(t, "year");
        track->compilation = json_bool_or_false(t, "compilation") ? 1 : 0;

        track->mediatype = ITDB_MEDIATYPE_AUDIO;
        track->transferred = TRUE;

        json_int_t mtime = json_int_or_zero(t, "mtime");
        track->time_added = (mtime > 0) ? (time_t)mtime : now;
        track->time_modified = (mtime > 0) ? (time_t)mtime : now;

        const char *art_path = json_str_or_empty(t, "artwork_path");
        if (art_path[0] != '\0') {
            if (itdb_track_set_thumbnails(track, art_path)) {
                art_attached++;
            } else {
                fprintf(stderr, "WARNING: Failed to attach artwork %s for '%s'\n",
                        art_path, track->title);
            }
        }

        itdb_track_add(itdb, track, -1);
        itdb_playlist_add_track(mpl, track, -1);
        track_ptrs[i] = track;
    }

    /* Add imported playlists */
    size_t playlist_count = 0;
    json_t *playlists_arr = json_object_get(root, "playlists");
    if (playlists_arr && json_is_array(playlists_arr)) {
        size_t n_pl = json_array_size(playlists_arr);
        for (size_t i = 0; i < n_pl; i++) {
            json_t *pl_obj = json_array_get(playlists_arr, i);
            if (!json_is_object(pl_obj)) continue;

            const char *pl_name = json_str_or_empty(pl_obj, "name");
            json_t *indices = json_object_get(pl_obj, "track_indices");
            if (pl_name[0] == '\0' || !indices || !json_is_array(indices)) {
                continue;
            }

            Itdb_Playlist *pl = itdb_playlist_new(pl_name, FALSE);
            itdb_playlist_add(itdb, pl, -1);

            size_t n_idx = json_array_size(indices);
            for (size_t j = 0; j < n_idx; j++) {
                json_t *idx_val = json_array_get(indices, j);
                if (!json_is_integer(idx_val)) continue;
                json_int_t idx = json_integer_value(idx_val);
                if (idx >= 0 && (size_t)idx < track_count && track_ptrs[idx] != NULL) {
                    itdb_playlist_add_track(pl, track_ptrs[idx], -1);
                }
            }
            playlist_count++;
        }
    }

    printf("Writing iTunesDB (%zu tracks, %zu with artwork, %zu playlists)...\n",
           track_count, art_attached, playlist_count);

    GError *write_err = NULL;
    if (!itdb_write(itdb, &write_err)) {
        fprintf(stderr, "ERROR: Failed to write iTunesDB: %s\n",
                write_err ? write_err->message : "unknown error");
        if (write_err) g_error_free(write_err);
        g_free(track_ptrs);
        itdb_free(itdb);
        json_decref(root);
        return 1;
    }

    printf("Successfully wrote iTunesDB and ArtworkDB to %s\n", mountpoint);

    g_free(track_ptrs);
    itdb_free(itdb);
    json_decref(root);
    return 0;
}
