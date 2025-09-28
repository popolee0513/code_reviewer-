import os
import zipfile
from fastapi import FastAPI, UploadFile, File, Form
from typing import List
from pydantic import BaseModel, Field
from langchain.schema import Document
from langchain.chat_models import ChatOpenAI
from langchain_openai import OpenAI
from langchain.prompts import ChatPromptTemplate
from langchain.output_parsers.openai_functions import JsonOutputFunctionsParser
from langchain.utils.openai_functions import convert_pydantic_to_openai_function
from langchain_core.output_parsers import StrOutputParser
from langchain.vectorstores import FAISS
from langchain.embeddings.openai import OpenAIEmbeddings
from langchain.chains import RetrievalQA

# 初始化 FastAPI
app = FastAPI()

# 將 OPENAI_API_KEY 設為你的 key
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
if not OPENAI_API_KEY:
    raise ValueError("請設定 OPENAI_API_KEY 環境變數")

os.environ["OPENAI_API_KEY"] = OPENAI_API_KEY

# 輔助函式
def find_readme_md_file(folder_path: str) -> str | None:
    for root, _, files in os.walk(folder_path):
        for filename in files:
            if filename == 'README.md':
                with open(os.path.join(root, filename), 'r', encoding='utf-8') as f:
                    content = f.read()
                    return content
    return None

def ask_execution_plan_suggestion(texts: str):
    llm = OpenAI(temperature=0)
    prompt = ChatPromptTemplate.from_messages([
        ("system", "Please suggest execution plans on how to set up the project"),
        ("user", "Here is the markdown content:\n{document}\nPlease answer clearly and concisely.")
    ])
    chain = prompt | llm | StrOutputParser()
    response = chain.invoke({"document":texts})
    return response

# Feature與Implementation模型
class Feature(BaseModel):
    api_feature: str = Field(..., description="A single API function description extracted from the text")

class APIFeatures(BaseModel):
    features: List[Feature] = Field(..., description="List of API features described in the input")

class ImplementationLocation(BaseModel):
    file: str = Field(..., description="The relative path to the source code file")
    function: str = Field(..., description="The name of the function where the feature is implemented")
    lines: str = Field(..., description="The line number range in the file, e.g., '20-25'")

class ImplementationLocations(BaseModel):
    implementation_location: List[ImplementationLocation] = Field(
        ..., 
        description="A list of locations where the feature is implemented"
    )

# 判斷支援的程式碼檔案格式
SUPPORTED_EXTS = [".py", ".js", ".ts", ".jsx", ".java", ".go", ".rb", ".php"]

def is_code_file(filename: str) -> bool:
    return any(filename.lower().endswith(ext) for ext in SUPPORTED_EXTS)

def read_code_files_recursive(folder_path: str) -> List[dict]:
    code_files = []
    for root, dirs, files in os.walk(folder_path):
        for fn in files:
            if is_code_file(fn):
                full = os.path.join(root, fn)
                try:
                    with open(full, 'r', encoding='utf-8') as f:
                        content = f.read()
                except Exception as e:
                    print(f"無法讀取檔案 {full}：{e}")
                    continue
                code_files.append({
                    "filepath": full,
                    "content": content
                })
    return code_files

def chunk_lines(lines: List[str], chunk_size: int = 128, chunk_overlap: int = 0) -> List[dict]:
    chunks = []
    start = 0
    total_lines = len(lines)
    while start < total_lines:
        end = min(start + chunk_size, total_lines)
        chunk_lines = lines[start:end]
        chunks.append({
            "content": "\n".join(chunk_lines),
            "start_line": start + 1,
            "end_line": end
        })
        start += chunk_size - chunk_overlap
    return chunks

def create_documents_from_folder(folder_path: str, chunk_size=128, chunk_overlap=0) -> List[Document]:
    code_files = read_code_files_recursive(folder_path)
    docs = []
    for cf in code_files:
        lines = cf['content'].splitlines()
        chunks = chunk_lines(lines, chunk_size, chunk_overlap)
        for i, chunk in enumerate(chunks):
            meta = {
                "file": os.path.relpath(cf['filepath'], folder_path).replace("\\", "/"),
                "chunk_index": i,
                "start_line": chunk["start_line"],
                "end_line": chunk["end_line"],
            }
            docs.append(Document(page_content=chunk["content"], metadata=meta))
    return docs

# API 主端點
@app.post("/analyze-project/")
async def analyze_project(
    zip_file: UploadFile = File(...),
    project_need: str = Form(...)
):
    # 1. 儲存上傳 zip 檔
    os.makedirs("./temp_upload", exist_ok=True)
    zip_path = f"./temp_upload/{zip_file.filename}"
    with open(zip_path, "wb") as f:
        f.write(await zip_file.read())

    # 2. 解壓 zip
    extract_folder = "./temp_upload/extracted"
    if os.path.exists(extract_folder):
        import shutil
        shutil.rmtree(extract_folder)
    os.makedirs(extract_folder, exist_ok=True)

    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
        zip_ref.extractall(extract_folder)

    folder = extract_folder + "/" + zip_file.filename.replace(".zip","")

    # 3. 找README.md
    md_contents = find_readme_md_file(folder)
    md_result = ask_execution_plan_suggestion(md_contents) if md_contents else "No README.md found"

    # 4. 初始化模型和chain
    model = ChatOpenAI(model="gpt-4o-mini", temperature=0)
    extraction_functions = [convert_pydantic_to_openai_function(APIFeatures)]
    extraction_model = model.bind(
                functions=extraction_functions,
                function_call={"name": "APIFeatures"}
    )
    prompt = ChatPromptTemplate.from_messages([
                ("system", "Think carefully, and then tag the text as instructed"),
                ("user", "{input}")
            ])
    tagging_chain = prompt | extraction_model | JsonOutputFunctionsParser()

    # 5. 擷取 API 功能
    features_resp = tagging_chain.invoke({"input": project_need})
    features = [f["api_feature"] for f in features_resp['features']]

    # 6. 讀取檔案並建立文件向量庫
    embeddings = OpenAIEmbeddings(disallowed_special=())
    docs = create_documents_from_folder(folder)
    docsearch = FAISS.from_documents(docs, embedding=embeddings)

    # 7. 建立QA chain
    llm = ChatOpenAI(model_name='gpt-3.5-turbo', temperature=0)
    qa = RetrievalQA.from_chain_type(
        llm=llm,
        retriever=docsearch.as_retriever(search_kwargs={"k":15}),
        chain_type="stuff",
        return_source_documents=True
    )

    # 8. 取得功能實作位置
    extraction_functions_impl = [convert_pydantic_to_openai_function(ImplementationLocations)]
    extraction_model_impl = model.bind(
                functions=extraction_functions_impl,
                function_call={"name": "ImplementationLocations"}
    )
    prompt_impl = ChatPromptTemplate.from_messages([
                ("system", "Think carefully, and then tag the text as instructed"),
                ("user", "{input}")
            ])
    tagging_chain_impl = prompt_impl | extraction_model_impl | JsonOutputFunctionsParser()

    feature_analysis = []
    for feature in features:
        query = f"""
        Where is the '{feature}' feature implemented?

        Please strictly follow these instructions:

        - Return a JSON object with key "implementation_location", which is an array of objects.
        - Each object must have keys: "file", "function", and "lines".
        - "file" must be the full relative path from project root, e.g. "src/modules/message/message.resolver.ts".
        - "function" must be the exact function name as in source code.
        - "lines" must be exactly the start and end line numbers of the function, formatted "startLine-endLine".
        - If multiple adjacent or overlapping line ranges (e.g. "18-20" and "21-22") occur, merge them into "18-22".
        - You must inspect the function body and confirm it implements the feature.
        - List **all** matching functions, including in resolver and service files.
        - Exclude constructors, test files (*.spec.ts), entity files (*.entity.ts), module files (*.module.ts).
        - Return only the valid JSON, with no extra text.
        """
        result = qa.invoke(query)
        impl_locs = tagging_chain_impl.invoke({"input": result['result']})
        feature_analysis.append({
            "feature_description": feature,
            "implementation_location": impl_locs['implementation_location']
        })

    # 9. 回傳結果
    return {
        "execution_plan_suggestion": md_result,
        "feature_analysis": feature_analysis,
    }
