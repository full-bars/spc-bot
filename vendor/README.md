# Vendored crates

`tokio-xmpp` is xmpp-rs at revision 09640de5 (MPL-2.0) with one change in
`src/xmlstream/common.rs`: an unknown stream-level element is skipped and
logged instead of ending the stream. Drop this copy when upstream does the same.
