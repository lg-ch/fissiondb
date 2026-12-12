/* Fuse an OR group one 65536-ID block at a time. The 8192-byte destination
 * stays local while all immutable input containers contribute. The optional
 * retained-input scratch is additional to the cache and ordinary one-payload
 * read/decode temporary; all of them remain inside the measured cgroup. */
#ifndef FILTER_FUSION_SCRATCH
#define FILTER_FUSION_SCRATCH (UINT64_C(256) * 1024 * 1024)
#endif

typedef struct {
    const roaring_bitmap_t *bitmap;
    FilterPostingEntry *pin;
    int32_t position;
} FilterFusionInput;

static void filter_fusion_range(uint64_t *bits, uint32_t first, uint32_t end) {
    if (first >= end) return;
    uint32_t a = first >> 6, z = (end - 1) >> 6;
    uint64_t low = UINT64_MAX << (first & 63);
    uint64_t high = UINT64_MAX >> (63 - ((end - 1) & 63));
    if (a == z) { bits[a] |= low & high; return; }
    bits[a] |= low;
    if (z > a + 1) memset(bits + a + 1, 255, (size_t)(z - a - 1) * 8);
    bits[z] |= high;
}

/* 1: fused; 0: exact lazy fallback; -1: failed payload validation. */
static int filter_cache_fused_group(const AnchorLive *l,
                                    const BaseTagEntry *const *entries, int count,
                                    roaring_bitmap_t *group, AnchorFilterProfile *p) {
    uint64_t *stats = p ? p->fusion_values : NULL;
    if (stats) { stats[0] = 1; stats[1] = FILTER_FUSION_SCRATCH; }
    if (!entries || count < 2) return 0;
    uint64_t unique = 0, serialized = 0, last = UINT64_MAX;
    for (int i = 0; i < count; i++) if (entries[i]->offset != last) {
        if (entries[i]->size > UINT64_MAX - serialized) {
            if (stats) stats[4]++;
            return 0;
        }
        unique++; serialized += entries[i]->size; last = entries[i]->offset;
    }
    if (unique < 2) return 0;
    uint64_t state[3]; anchor_live_filter_cache_state(l, state);
    uint64_t refs_bytes = unique * sizeof(FilterFusionInput) + 64 + 8192;
    /* A cheap preflight only. Exact allocated capacities govern admission
     * after each decode, including ARRAY/RUN capacity and allocator overhead. */
    if (refs_bytes > FILTER_FUSION_SCRATCH ||
        (serialized > state[1] && serialized - state[1] > FILTER_FUSION_SCRATCH - refs_bytes)) {
        if (stats) stats[4]++;
        return 0;
    }
    FilterFusionInput *inputs = calloc((size_t)unique, sizeof(*inputs));
    if (!inputs) { if (stats) stats[4]++; return 0; }
    int held = 0, rc = 0;
    uint64_t scratch = refs_bytes, started = 0;
    if (stats && scratch > stats[2]) stats[2] = scratch;
    last = UINT64_MAX;
    for (int i = 0; i < count; i++) {
        const BaseTagEntry *entry = entries[i];
        if (entry->offset == last) continue;
        last = entry->offset;
        FilterFusionInput *input = inputs + held;
        int declined = 0;
        input->bitmap = filter_cache_acquire_bounded(l, entry, p, &input->pin,
                                                    FILTER_FUSION_SCRATCH - scratch, &declined);
        if (!input->bitmap) { if (!declined) rc = -1; goto done; }
        held++;
        if (!input->pin) scratch += filter_cache_bitmap_bytes(input->bitmap);
        if (stats && scratch > stats[2]) stats[2] = scratch;
    }
    started = base_tag_profile_now(p);
    for (;;) {
        uint32_t key = 65536;
        for (int i = 0; i < held; i++) {
            const roaring_array_t *a = &inputs[i].bitmap->high_low_container;
            int32_t pos = inputs[i].position;
            if (pos < a->size && a->keys[pos] < key) key = a->keys[pos];
        }
        if (key == 65536) break;
        uint64_t words[1024] = {0};
        for (int i = 0; i < held; i++) {
            FilterFusionInput *input = inputs + i;
            const roaring_array_t *a = &input->bitmap->high_low_container;
            int32_t pos = input->position;
            if (pos >= a->size || a->keys[pos] != key) continue;
            uint8_t type = a->typecodes[pos];
            const void *container = container_unwrap_shared(a->containers[pos], &type);
            input->position++;
            if (type == BITSET_CONTAINER_TYPE_CODE) {
                const bitset_container_t *b = container;
                for (int w = 0; w < 1024; w++) words[w] |= b->array[w];
                if (stats) stats[6] += 1024;
            } else if (type == ARRAY_CONTAINER_TYPE_CODE) {
                const array_container_t *b = container;
                for (int j = 0; j < b->cardinality; j++) {
                    uint32_t id = b->array[j]; words[id >> 6] |= UINT64_C(1) << (id & 63);
                }
                if (stats) stats[5] += (uint64_t)b->cardinality;
            } else if (type == RUN_CONTAINER_TYPE_CODE) {
                const run_container_t *b = container;
                for (int j = 0; j < b->n_runs; j++)
                    filter_fusion_range(words, b->runs[j].value,
                                        (uint32_t)b->runs[j].value + (uint32_t)b->runs[j].length + 1);
            } else goto done;
        }
        uint32_t cardinality = 0;
        for (int w = 0; w < 1024; w++) cardinality += (uint32_t)__builtin_popcountll(words[w]);
        if (cardinality && cardinality <= 4096) {
            array_container_t *output = array_container_create_given_capacity((int32_t)cardinality);
            if (!output) goto done;
            int position = 0;
            for (int w = 0; w < 1024; w++) {
                uint64_t value = words[w];
                while (value) {
                    output->array[position++] = (uint16_t)(w * 64 + __builtin_ctzll(value));
                    value &= value - 1;
                }
            }
            output->cardinality = (int32_t)cardinality;
            ra_append(&group->high_low_container, (uint16_t)key, output, ARRAY_CONTAINER_TYPE_CODE);
        } else if (cardinality) {
            bitset_container_t *output = bitset_container_create();
            if (!output) goto done;
            memcpy(output->array, words, sizeof(words)); output->cardinality = (int32_t)cardinality;
            ra_append(&group->high_low_container, (uint16_t)key, output, BITSET_CONTAINER_TYPE_CODE);
        }
    }
    if (p) p->values[12] += (uint64_t)count - unique;
    if (stats) stats[3]++;
    rc = 1;
done:
    if (started) {
        uint64_t elapsed = base_tag_profile_now(p) - started;
        p->values[8] += elapsed; stats[7] += elapsed;
    }
    for (int i = 0; i < held; i++) filter_cache_release(l, inputs[i].pin, inputs[i].bitmap);
    free(inputs);
    if (rc == 0) { roaring_bitmap_clear(group); if (stats) stats[4]++; }
    return rc;
}
