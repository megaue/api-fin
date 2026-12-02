pipeline {
    agent any

    parameters {
        string(name: 'BRANCH_NAME', defaultValue: 'main', description: 'Branch a ser executada')
        string(name: 'REGISTRY', defaultValue: 'registry.megaue.com.br', description: 'Registry de imagens')
        string(name: 'REGISTRY_CREDENTIALS_ID', defaultValue: 'registry-credentials', description: 'Credencial Jenkins (usuário/senha) do registry')
    }

    environment {
        // fallback p/ default: builds disparados sem parâmetros (ex.: 1º build após mudar o Jenkinsfile) vêm com params vazios
        REGISTRY = "${params.REGISTRY ?: 'registry.megaue.com.br'}"
        IMAGE = "${params.REGISTRY ?: 'registry.megaue.com.br'}/api-fin"
        TAG   = "${env.GIT_COMMIT?.take(8) ?: env.BUILD_NUMBER}"
    }

    options {
        timestamps()
        disableConcurrentBuilds()
        timeout(time: 20, unit: 'MINUTES')
    }

    stages {
        stage('Testes') {
            // roda no mesmo nó (docker run) — `agent { docker }` num stage exigiria um 2º executor
            // e trava o build, pois o Jenkins tem só 1 executor e o `agent any` já o ocupa.
            steps {
                // só testes unitários: os de integração (RUN_INTEGRATION=1) gravam no banco
                sh '''
                    docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$WORKSPACE":/src:ro python:3.13-slim sh -c \
                      "cp -r /src /app && cd /app && pip install --no-cache-dir -r requirements.txt && python -m pytest -q -p no:cacheprovider"
                '''
            }
        }

        stage('Build') {
            steps { sh 'docker build -t "$IMAGE:$TAG" -t "$IMAGE:latest" .' }
        }

        stage('Push') {
            when { expression { (params.BRANCH_NAME ?: 'main') == 'main' } }
            steps {
                withCredentials([usernamePassword(credentialsId: (params.REGISTRY_CREDENTIALS_ID ?: 'registry-credentials'),
                                                  usernameVariable: 'REG_USER', passwordVariable: 'REG_PASS')]) {
                    sh '''
                        echo "$REG_PASS" | docker login "${REGISTRY%%/*}" -u "$REG_USER" --password-stdin
                        docker push "$IMAGE:$TAG"
                        docker push "$IMAGE:latest"
                    '''
                }
            }
        }

        stage('Deploy') {
            when { expression { (params.BRANCH_NAME ?: 'main') == 'main' } }
            steps {
                // TODO(devops): implantar "$IMAGE:$TAG" no ambiente alvo, injetando como segredos
                // as variáveis DATABASE_URL e API_TOKEN (ver DEPLOY.md). Nunca registrar seus valores no log.
                echo "Implantar ${env.IMAGE}:${env.TAG}"
            }
        }
    }

    post {
        always { sh 'docker logout "${REGISTRY%%/*}" || true' }
    }
}
