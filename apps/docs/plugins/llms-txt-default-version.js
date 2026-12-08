// Wraps @writechoice/docusaurus-plugin-llms-txt so llms.txt and llms-full.txt
// index only the default docs version (lastVersion). The plugin merges every
// version's sidebars and lets the last loaded version (the oldest) win doc-id
// lookups. Docs of other versions are still passed on, so their .md copies are
// written.
const llmsTxt = require('@writechoice/docusaurus-plugin-llms-txt');

module.exports = function llmsTxtDefaultVersion(context, options) {
  const plugin = llmsTxt(context, options);
  const allContentLoaded = plugin.allContentLoaded;
  return {
    ...plugin,
    async allContentLoaded({allContent, ...rest}) {
      const docsContent = {};
      for (const [id, content] of Object.entries(allContent['docusaurus-plugin-content-docs'] ?? {})) {
        const versions = content.loadedVersions ?? [];
        docsContent[id] = {
          ...content,
          loadedVersions: [
            ...versions.filter((v) => !v.isLast).map((v) => ({...v, sidebars: {}})),
            ...versions.filter((v) => v.isLast),
          ],
        };
      }
      return allContentLoaded({
        allContent: {...allContent, 'docusaurus-plugin-content-docs': docsContent},
        ...rest,
      });
    },
  };
};
