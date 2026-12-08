-- Existing approval and low-risk settings retain their original authority.
alter table workspace_private.settings
    add column persistent_agent_consent boolean not null default false,
    add column auto_index boolean not null default true,
    drop constraint settings_action_policy_check,
    add constraint settings_action_policy_check
        check (action_policy in ('approval','low_risk','allow_all')),
    add constraint settings_allow_all_consent
        check (action_policy <> 'allow_all' or persistent_agent_consent);
