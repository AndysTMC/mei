/**
 * Centralized immutable frontend constants grouped by architectural domain.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

/** Image and text file viewer safety caps (decision 0034, PERF-03). */
export const ViewerLimits = {
    /** Text past this is truncated with a note: longer labels slow Shell layout. */
    MAX_TEXT_BYTES: 256 * 1024,
    /** Image dimension cap per axis to prevent compositor OOM on huge images. */
    MAX_IMAGE_DIMENSION: 8192,
    /** Total pixel budget (25 MP) before falling back to "Open in its app". */
    MAX_IMAGE_PIXELS: 25_000_000,
    /** Maximum zoomed texture dimension per axis inside GNOME Shell. */
    MAX_ZOOM_DIMENSION: 4096,
    /** Header bytes read asynchronously during image dimension probing. */
    IMAGE_HEADER_BYTES: 64 * 1024,
} as const;

/** Attachment limits matching the Python runtime wire protocol (`mei.protocol`). */
export const AttachmentLimits = {
    MAX_CHARS: 8_000,
    MAX_DROPPED_FILES: 20,
    MAX_PATH_CHARS: 4096,
    MAX_TITLE_CHARS: 500,
    MAX_APP_CHARS: 200,
    PREVIEW_CHARS: 60,
    MAX_DRAFT_CONVERSATIONS: 50,
} as const;

/** Timeline rendering and cache bounds (PERF-02). */
export const TimelineLimits = {
    /** Initial expanded message window so opening long conversations stays responsive. */
    INITIAL_WINDOW_ITEMS: 60,
    /** Items revealed per click of "Show earlier messages". */
    PAGE_STEP_ITEMS: 60,
    /** Maximum cached desktop screenshot descriptors in the controller. */
    MAX_PICTURES_CACHE: 50,
} as const;

/** D-Bus, streaming, animation, and Settings persistence timings (milliseconds). */
export const UiTimings = {
    CALL_TIMEOUT_MS: 10_000,
    RECONNECT_FAST_MS: 300,
    RECONNECT_SLOW_MS: 5_000,
    STREAM_RENDER_MS: 50,
    SCROLL_SETTLE_MS: 33,
    COPIED_FOR_MS: 1500,
    SAVE_RETRY_MS: 5000,
    CLOSE_FLUSH_TIMEOUT_MS: 3000,
} as const;
