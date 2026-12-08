`update-python-dependencies` now drops the cutoff exceptions the refreshed lock no longer needs and checks the rest, as
`upgrade-release-tools` does, so a repository needs only one of the two. A scheduled run now fails on an exception
without an `# expires` comment, on an expired one the refreshed lock still needs, and on an `uploaded-prior-to` in
`[[tool.nab.package-rules]]`.
