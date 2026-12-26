// UNCOMPILED DRAFT — DO NOT ATTACH WITHOUT RUST CI VERIFICATION
//! UNCOMPILED DRAFT — DO NOT ATTACH WITHOUT RUST CI VERIFICATION
//!
//! Drop-in regression tests for `codex-rs/app-server/src/message_processor_thread_lifecycle_tests.rs`.
//!
//! Covers the unresolved subagent auto-subscription ownership leak on:
//! 1. Default Codex (`multi_agent_v2 = false`, `multi_agent_v1` namespace) after `thread/unsubscribe(parent)`.
//! 2. Default Codex (`multi_agent_v2 = false`) when a passive observer remains connected after owner disconnect.
//! 3. Ephemeral MAv2 (`multi_agent_v2 = true`, `ephemeral = true`) after `thread/unsubscribe(parent)`.
//! 4. Ephemeral MAv2 (`multi_agent_v2 = true`, `ephemeral = true`) when a passive observer remains connected after owner disconnect.
//!
//! These tests follow the exact harness helpers already defined in
//! `codex-rs/app-server/src/message_processor_thread_lifecycle_tests.rs`
//! (`send_request`, `read_response_from`, `build_test_processor`, `MockResponsesConfig`).
//!
//! NOTE: This file is a standalone upstream proposal artifact; it has not been
//! compiled locally because this Phase 3 host does not have a Rust toolchain installed.

#[test_case(false, false, false; "v1_default_unsub_unloads_child")]
#[test_case(false, false, true; "v1_default_passive_observer_unloads_child_after_owner_disconnect")]
#[test_case(true, true, false; "v2_ephemeral_unsub_unloads_child")]
#[test_case(true, true, true; "v2_ephemeral_passive_observer_unloads_child_after_owner_disconnect")]
#[tokio::test]
async fn subagent_does_not_leak_via_auto_subscribed_ownership(
    enable_v2: bool,
    ephemeral: bool,
    passive_observer: bool,
) -> Result<()> {
    let done = responses::sse(vec![
        responses::ev_response_created("done"),
        responses::ev_assistant_message("done", "Done"),
        responses::ev_completed("done"),
    ]);
    let spawn_call = if enable_v2 {
        responses::ev_function_call_with_namespace(
            "spawn",
            "collaboration",
            "spawn_agent",
            &json!({
                "task_name": "child",
                "message": "Reply done",
                "fork_turns": "none"
            })
            .to_string(),
        )
    } else {
        responses::ev_function_call_with_namespace(
            "spawn",
            "multi_agent_v1",
            "spawn_agent",
            &json!({"message": "Reply done"}).to_string(),
        )
    };
    let (server, _completions) = start_streaming_sse_server(vec![
        vec![StreamingSseChunk {
            gate: None,
            body: responses::sse(vec![
                responses::ev_response_created("spawn"),
                spawn_call,
                responses::ev_completed("spawn"),
            ]),
        }],
        vec![StreamingSseChunk {
            gate: None,
            body: done.clone(),
        }],
        vec![StreamingSseChunk {
            gate: None,
            body: done,
        }],
    ])
    .await;

    let home = TempDir::new()?;
    let pid_file = home.path().join("mcp.pid");
    let mut mock = MockResponsesConfig::new(server.uri())
        .with_root_config("thread_unload_delay_secs = 0\napprovals_reviewer = \"user\"")
        .with_extra_config(&format!(
            r#"[agents]
max_depth = 3

[mcp_servers.probe]
command = {}

[mcp_servers.probe.env]
MCP_TEST_PID_FILE = {}
"#,
            toml::Value::String(stdio_server_bin()?),
            toml::Value::String(pid_file.to_string_lossy().into_owned()),
        ))
        .enable_feature(Feature::Collab);
    if enable_v2 {
        mock = mock.enable_feature(Feature::MultiAgentV2);
    }
    mock.write(home.path())?;

    let config = Arc::new(
        ConfigBuilder::default()
            .codex_home(home.path().to_path_buf())
            .build()
            .await?,
    );
    let auth =
        AuthManager::shared_from_config(config.as_ref(), /*enable_codex_api_key_env*/ false)
            .await?;
    let (processor, mut outgoing) = build_test_processor(config, auth).await;
    let mut created = processor.thread_created_receiver();
    let owner_id = ConnectionId(1);
    let observer_id = ConnectionId(2);
    let owner = Arc::new(ConnectionSessionState::new(ConnectionOrigin::WebSocket));
    let observer = Arc::new(ConnectionSessionState::new(ConnectionOrigin::WebSocket));

    let result: Result<()> = async {
        send_request(
            &processor,
            owner_id,
            &owner,
            json!({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "owner", "version": "1"},
                "capabilities": {"experimentalApi": true}
            }}),
        )
        .await;
        let _: InitializeResponse =
            read_response_from(&mut outgoing, owner_id, /*request_id*/ 1).await;
        processor
            .connection_initialized(owner_id, owner.request_attestation())
            .await;

        if passive_observer {
            send_request(
                &processor,
                observer_id,
                &observer,
                json!({"id": 1, "method": "initialize", "params": {
                    "clientInfo": {"name": "passive-observer", "version": "1"}
                }}),
            )
            .await;
            let _: InitializeResponse =
                read_response_from(&mut outgoing, observer_id, /*request_id*/ 1).await;
            processor
                .connection_initialized(observer_id, observer.request_attestation())
                .await;
        }

        send_request(
            &processor,
            owner_id,
            &owner,
            json!({"id": 2, "method": "thread/start", "params": {"ephemeral": ephemeral}}),
        )
        .await;
        let parent: ThreadStartResponse =
            read_response_from(&mut outgoing, owner_id, /*request_id*/ 2).await;

        send_request(
            &processor,
            owner_id,
            &owner,
            json!({"id": 3, "method": "turn/start", "params": {
                "threadId": parent.thread.id,
                "input": [{"type": "text", "text": "Spawn a child and finish"}]
            }}),
        )
        .await;
        let _: TurnStartResponse =
            read_response_from(&mut outgoing, owner_id, /*request_id*/ 3).await;

        let child_id = timeout(Duration::from_secs(/*secs*/ 10), created.recv()).await??;
        let child_runtime = Arc::downgrade(
            &processor
                .thread_processor
                .thread_manager
                .get_thread(child_id)
                .await?,
        );
        let initial_subscribers = if passive_observer {
            vec![owner_id, observer_id]
        } else {
            vec![owner_id]
        };
        processor
            .try_attach_thread_listener(child_id, initial_subscribers)
            .await;

        // Wait for parent turn completion so both parent and child are idle.
        timeout(Duration::from_secs(/*secs*/ 10), async {
            loop {
                if let OutgoingEnvelope::ToConnection {
                    connection_id,
                    message: OutgoingMessage::AppServerNotification(notification),
                    ..
                } = outgoing.recv().await.context("outgoing channel closed")?
                    && connection_id == owner_id
                    && let ServerNotification::TurnCompleted(completed) =
                        notification.notification
                    && completed.thread_id == parent.thread.id
                {
                    return anyhow::Ok(());
                }
            }
        })
        .await
        .context("parent turn did not complete")??;

        if passive_observer {
            processor.connection_closed(owner_id, &owner).await;
        } else {
            send_request(
                &processor,
                owner_id,
                &owner,
                json!({"id": 4, "method": "thread/unsubscribe", "params": {
                    "threadId": parent.thread.id
                }}),
            )
            .await;
            let _ = read_response_from::<serde_json::Value>(&mut outgoing, owner_id, 4).await;
        }

        timeout(Duration::from_secs(/*secs*/ 10), async {
            loop {
                let loaded = processor
                    .thread_processor
                    .thread_manager
                    .list_thread_ids()
                    .await;
                if loaded.is_empty() && child_runtime.upgrade().is_none() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(/*millis*/ 25)).await;
            }
        })
        .await
        .context("subagent remained loaded after parent release")?;

        Ok(())
    }
    .await;

    drop(outgoing);
    processor.clear_runtime_references();
    processor.shutdown_threads().await;
    server.shutdown().await;
    result
}
