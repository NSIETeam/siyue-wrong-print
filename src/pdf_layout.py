"""Explicit render identities: historical snapshots keep their original layout."""

LEGACY_RENDER_VERSION = 'legacy-v1'
CURRENT_RENDER_VERSION = 'personal-header-v2'
MATERIAL_RENDER_VERSION = 'personal-materials-v3'
FIT_RENDER_VERSION = 'personal-fit-v4'
SOURCE_LABEL_RENDER_VERSION = 'personal-fit-v5'
READABLE_FIT_RENDER_VERSION = 'personal-fit-v6'
DEFAULT_RENDER_VERSION = READABLE_FIT_RENDER_VERSION
SOURCE_LABEL_RENDER_VERSIONS = (SOURCE_LABEL_RENDER_VERSION, READABLE_FIT_RENDER_VERSION)
# v5 changes the visible material label only; all fitted geometry stays v4.
# v6 changes only the trusted-font fit floor; earlier snapshots retain 9pt.
FIT_RENDER_VERSIONS = (FIT_RENDER_VERSION, *SOURCE_LABEL_RENDER_VERSIONS)
MATERIAL_RENDER_VERSIONS = (MATERIAL_RENDER_VERSION, *FIT_RENDER_VERSIONS)
PERSONAL_RENDER_VERSIONS = (CURRENT_RENDER_VERSION, *MATERIAL_RENDER_VERSIONS)
SUPPORTED_RENDER_VERSIONS = (LEGACY_RENDER_VERSION, *PERSONAL_RENDER_VERSIONS)

# Only these controlled teaching labels may enter a v5 source title. Missing
# or unrecognised metadata uses the existing neutral title, never a filename.
SOURCE_KIND_LABELS = {'pretest': '课前测', 'classroom_test': '课堂训练',
                      'handout': '其他', 'other': '其他'}
