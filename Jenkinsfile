pipeline {
    agent any

    parameters {
        string(name: 'REGISTRY', defaultValue: '', description: 'Registry de imagens, ex.: registry.exemplo.com/megaue')
        string(name: 'REGISTRY_CREDENTIALS_ID', defaultValue: 'registry-credentials', description: 'Credencial Jenkins (usuário/senha) do registry')
    }

    environment {
        IMAGE = "${params.REGISTRY}/api-fin"
        TAG   = "${env.GIT_COMMIT?.take(8) ?: env.BUILD_NUMBER}"
    }

    options {
        timestamps()
        disableConcurrentBuilds()
        timeout(time: 20, unit: 'MINUTES')
    }

    stages {
        stage('Testes') {
            agent { docker { image 'python:3.13-slim'; args '-u root' } }
            steps {
                // só testes unitários: os de integração (RUN_INTEGRATION=1) gravam no banco
                sh '''
                    pip install --no-cache-dir -r requirements.txt
                    python -m pytest -q
                '''
            }
        }

        stage('Build') {
            steps { sh 'docker build -t "$IMAGE:$TAG" -t "$IMAGE:latest" .' }
        }

        stage('Push') {
            when { branch 'main' }
            steps {
                withCredentials([usernamePassword(credentialsId: params.REGISTRY_CREDENTIALS_ID,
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
            when { branch 'main' }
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
