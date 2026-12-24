{{/*
Expand the name of the chart.
*/}}
{{- define "cuga.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "cuga.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "cuga.labels" -}}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
app.kubernetes.io/name: {{ include "cuga.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "cuga.selectorLabels" -}}
app.kubernetes.io/name: {{ include "cuga.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Stop the install when env still uses a name that CUGA no longer reads.
The old name would be ignored and the pod would start on the default model.
*/}}
{{- define "cuga.validateEnv" -}}
{{- $renamed := dict "MODEL_NAME" "DYNACONF_LLM__MODEL_NAME" "AGENT_SETTING_CONFIG" "DYNACONF_LLM__MODEL_FILE" -}}
{{- range $old, $new := $renamed }}
{{- if hasKey ($.Values.env | default dict) $old }}
{{- fail (printf "env.%s is no longer read. Rename it to env.%s (see the Upgrade section in deployment/README.md)." $old $new) }}
{{- end }}
{{- end }}
{{- end }}
