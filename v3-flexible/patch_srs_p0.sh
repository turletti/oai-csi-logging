#!/bin/bash
# SRS power: OAI sets the p0 of the SRS resource set to -80 dBm (get_srs_resourceset in nr_radio_config.c), whatever
# the p0 of the PUSCH in the configuration of the gNB (p0_NominalWithGrant), with the same alpha (1) and the PUSCH
# closed loop. With p0_NominalWithGrant = -96, the SRS reaches the gNB 16 dB above the PUSCH: when the UE sends data,
# its power control raises it further and the SRS channel estimates reach the int16 limit (saturate_int16 in
# nr_srs_ls_channel_estimation), so the logged CSI carry clipping distortion instead of the noise.
# This patch sets the SRS p0 to p0_NominalWithGrant + SRS_P0_OFFSET (dB, 0 by default) from the cell configuration,
# in get_config_srs(); without p0_NominalWithGrant in the configuration, the OAI value (-80) is kept.
set -e
OAI_DIR=${OAI_DIR:-/oai-ran}
SRS_P0_OFFSET=${SRS_P0_OFFSET:-0}
FILE="$OAI_DIR/openair2/LAYER2/NR_MAC_gNB/nr_radio_config.c"
[ ! -f "$FILE" ] && echo "ERROR: $FILE not found" && exit 1
[[ "$SRS_P0_OFFSET" =~ ^-?[0-9]+$ ]] || { echo "ERROR: SRS_P0_OFFSET must be an integer (dB), got '$SRS_P0_OFFSET'"; exit 1; }
MARK="R2Lab: SRS p0 from the PUSCH p0_NominalWithGrant (patch_srs_p0.sh)"
if ! grep -qF "$MARK" "$FILE"; then
  ANCHOR='NR_SRS_ResourceSet_t *srs_resset = get_srs_resourceset(num_res_set, res_id, usage, k2, num_res_set, do_srs);'
  n=$(grep -cF "$ANCHOR" "$FILE" || true)
  [ "$n" != "1" ] && echo "ERROR: anchor found $n times (expected 1)" && exit 1
  sed -i "/NR_SRS_ResourceSet_t \*srs_resset = get_srs_resourceset(num_res_set, res_id, usage, k2, num_res_set, do_srs);/a\\
  { /* $MARK */\\
    const struct NR_SetupRelease_PUSCH_ConfigCommon *pusch_cc =\\
        scc && scc->uplinkConfigCommon && scc->uplinkConfigCommon->initialUplinkBWP\\
            ? scc->uplinkConfigCommon->initialUplinkBWP->pusch_ConfigCommon\\
            : NULL;\\
    if (pusch_cc && pusch_cc->present == NR_SetupRelease_PUSCH_ConfigCommon_PR_setup && pusch_cc->choice.setup\\
        && pusch_cc->choice.setup->p0_NominalWithGrant)\\
      *srs_resset->p0 = *pusch_cc->choice.setup->p0_NominalWithGrant + ($SRS_P0_OFFSET);\\
  }" "$FILE"
fi
grep -qF "$MARK" "$FILE" && grep -qF "*srs_resset->p0 = *pusch_cc->choice.setup->p0_NominalWithGrant" "$FILE" || {
  echo "ERROR: patch verification failed"; exit 1; }
echo "✅ $FILE: SRS p0 = PUSCH p0_NominalWithGrant + ($SRS_P0_OFFSET) dB"
