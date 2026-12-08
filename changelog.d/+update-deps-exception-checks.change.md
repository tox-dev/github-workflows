A scheduled `update-python-dependencies` run now fails on a cutoff exception without an `# expires` comment, on an
expired one the refreshed lock still needs, and on an `uploaded-prior-to` in `[[tool.nab.package-rules]]`.
